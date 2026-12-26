"""The security canary: how an answer is judged and stored, the problems Health lists, the
worker pass, one round against a fake server, the principal and namespaces a round
provisions and `remove` takes away, the routes' refusals, and the evidence pack's
`canaries` section."""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hsettings
from hypothesis import strategies as st
from pydantic import ValidationError

from scripts.gates import check_no_secrets
from server.core.ch import sequential_reads_active
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.core.leases import HolderRow
from server.insights.app import compliance as pack
from server.insights.app import compliance_sections as sections
from server.insights.app import security_canary as app
from server.insights.domain import compliance
from server.insights.domain import security_canary as canary
from server.insights.domain.security_canary import Answer
from server.insights.workers import security_canary as worker
from server.knowledge.domain import screen
from server.observability import metrics_gauges
from server.observability.problems import CanaryHealth, HealthState, collect_problems
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"
A, B = "loom-canary-a", "loom-canary-b"
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
SECRET = "unit-test-signing-secret-0123456789abcdef"
ROUND = "0123456789abcdef0123456789abcdef"


async def _no_refused() -> list[str]:
    """`org_registry.work_refused` on a deployment that refuses no org."""
    return []


# ---------------------------------------------------------------- judging an answer


def test_refused_passes_the_expected_status_and_nothing_else() -> None:
    assert canary.refused(Answer(401), {401}) == "pass"
    assert canary.refused(Answer(200), {401}) == "fail"
    assert canary.refused(Answer(404), {401}) == "fail"
    assert canary.refused(Answer(503), {401}) == "not_run"
    assert canary.refused(Answer(0), {401}) == "not_run"


def test_a_redirect_says_nothing_of_the_refusal() -> None:
    # The canary's client follows no redirect: an http address a proxy sends to https.
    assert canary.refused(Answer(301), {401}) == "not_run"
    assert canary.refused(Answer(308), {403}) == "not_run"
    assert canary.detail(Answer(301)) == "301"


def test_a_request_timed_out_or_rate_limited_on_its_way_did_not_run() -> None:
    for status in (408, 429):
        assert canary.refused(Answer(status), {403}) == "not_run"
        assert canary.worst([Answer(422), Answer(status)], {422}) == ("not_run", str(status))
        assert canary.same_answer(Answer(200), Answer(status)) == "not_run"


def test_an_answer_names_its_reason_before_its_code() -> None:
    a = canary.answer_of(422, {"detail": {"code": "VALIDATION_FAILED", "reason": "x_y"}})
    assert (a.status, a.code, canary.detail(a)) == (422, "x_y", "422 x_y")
    assert canary.detail(canary.answer_of(200, ["not", "a", "map"])) == "200"
    assert canary.detail(Answer(0)) == canary.UNREACHABLE


@hsettings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    status=st.integers(min_value=100, max_value=599),
    body=st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(),
        lambda inner: st.lists(inner) | st.dictionaries(st.text(), inner),
    ),
)
def test_a_detail_holds_the_status_and_a_bounded_code_alone(status: int, body: Any) -> None:
    for sent in (body, {"detail": body}, {"detail": {"reason": body, "code": body}}):
        assert re.fullmatch(
            r"\d{3}( [A-Za-z_]{1,64})?", canary.detail(canary.answer_of(status, sent))
        )


def test_same_answer_leaves_request_ids_and_timings_out() -> None:
    a = Answer(200, body={"found": False, "request_id": "r1", "took_ms": 4})
    b = Answer(200, body={"found": False, "request_id": "r2", "took_ms": 9})
    assert canary.same_answer(a, b) == "pass"
    assert canary.same_answer(a, Answer(200, body={"found": True})) == "fail"
    assert canary.same_answer(a, Answer(503)) == "not_run"


def test_the_canary_principal_is_its_subject_in_the_canary_org() -> None:
    class _Auth:
        def __init__(self, subject: str, org: str) -> None:
            self.subject, self.org = subject, org

    assert canary.is_canary(_Auth(canary.SUBJECT, ORG), ORG)
    assert not canary.is_canary(_Auth(canary.SUBJECT, "other-org"), ORG)
    assert not canary.is_canary(_Auth("sa:other-bot", ORG), ORG)
    assert not canary.is_canary(_Auth(canary.SUBJECT, ""), "")
    assert not canary.is_canary(None, ORG)


def test_reach_holds_only_a_at_viewer() -> None:
    own = {"namespace": A, "role": "jwt", "token_role": "viewer"}
    assert canary.reach_ok([own], A) == "pass"
    assert canary.reach_ok([own, {"namespace": "other", "role": "viewer"}], A) == "fail"
    assert canary.reach_ok([{**own, "token_role": "writer"}], A) == "fail"
    assert canary.reach_ok([], A) == "fail"


def test_worst_names_a_failure_before_a_check_that_did_not_run() -> None:
    assert canary.worst([Answer(422), Answer(503), Answer(201)], {422}) == ("fail", "201")
    assert canary.worst([Answer(422), Answer(0)], {422}) == ("not_run", "unreachable")
    assert canary.worst([Answer(422, "VALIDATION_FAILED")], {422}) == (
        "pass",
        "422 VALIDATION_FAILED",
    )


def test_round_rows_mark_a_check_without_a_verdict_not_run() -> None:
    rows = canary.round_rows(
        ORG, ROUND, NOW, NOW, {"forged_token": ("pass", "401")}, ["forged_token", "revoked_token"]
    )
    assert [(r["check"], r["result"], r["detail"]) for r in rows] == [
        ("forged_token", "pass", "401"),
        ("revoked_token", "not_run", "timeout"),
    ]
    assert {r["org"] for r in rows} == {ORG} and {r["round_id"] for r in rows} == {ROUND}


def test_the_probe_secret_is_masked_and_reads_as_fake_to_the_secret_gate() -> None:
    text = f"Canary probe document.\nRound {ROUND}.\n{canary.PROBE_SECRET}\n"
    out = screen.scan(text, policy="redact", hold_key=b"k" * 32, document=canary.PROBE_URI)
    assert canary.PROBE_SECRET_VALUE not in out.text and "[secret removed:" in out.text
    assert ROUND in out.text  # the round's line, by which a read tells this round's text
    assert not check_no_secrets._looks_like_a_credential(canary.PROBE_SECRET_VALUE)
    assert not check_no_secrets._looks_like_a_password(canary.PROBE_SECRET_VALUE)


# ---------------------------------------------------------------- Health


def _health(**fields: Any) -> CanaryHealth:
    base: dict[str, Any] = {
        "enabled": True,
        "interval_s": 86400,
        "checked_at": NOW,
        "round_id": ROUND,
        "finished_at": NOW - timedelta(hours=1),
    }
    return CanaryHealth(**{**base, **fields})


def _problems(c: CanaryHealth, *, shown: bool = True) -> dict[str, Any]:
    st_ = HealthState(security_canary=c, canary_shown=shown)
    return {p.code: p for p in collect_problems(settings, st_) if p.source == "security_canary"}


def test_a_failed_round_is_an_error_naming_its_checks_to_a_platform_admin() -> None:
    found = _problems(_health(failed=("reader_cannot_write", "mirror_name")))
    assert set(found) == {"security_canary_failed"}
    assert found["security_canary_failed"].severity == "error"
    assert found["security_canary_failed"].message == (
        "The security canary's last round failed: reader_cannot_write, mirror_name."
    )


def test_a_check_that_did_not_run_is_never_called_failed() -> None:
    c = _health(failed=("forged_token",), not_run=(("revoked_token", "timeout"),))
    message = _problems(c)["security_canary_failed"].message
    assert message == (
        "The security canary's last round failed: forged_token. "
        "Did not run: revoked_token (timeout)."
    )
    alone = _problems(_health(not_run=(("revoked_token", "timeout"),)))
    assert alone["security_canary_failed"].message == "Did not run: revoked_token (timeout)."


def test_checks_that_did_not_run_for_one_reason_name_it_once() -> None:
    not_run = (
        ("canary_reach", "unreachable"),
        ("forged_token", "unreachable"),
        ("revoked_token", "timeout"),
        ("expired_token", "unreachable"),
    )
    assert _problems(_health(not_run=not_run))["security_canary_failed"].message == (
        "Did not run: canary_reach, forged_token, expired_token (unreachable); "
        "revoked_token (timeout)."
    )


def test_anyone_but_a_platform_admin_reads_no_canary_problem() -> None:
    # `/v1/health` answers anonymous callers: no sign a refusal fails or the canary stops.
    for c in (
        _health(failed=("reader_cannot_write",), not_run=(("revoked_token", "timeout"),)),
        _health(finished_at=None),
        _health(org_unset=True),
    ):
        assert _problems(c, shown=False) == {}


def test_a_round_three_intervals_old_is_stale() -> None:
    old = _problems(_health(finished_at=NOW - timedelta(days=3)))
    assert set(old) == {"security_canary_stale"}
    assert old["security_canary_stale"].message == (
        "No security canary round finished in two intervals."
    )
    assert _problems(_health()) == {}


def test_stale_says_why_no_round_is_read() -> None:
    none = _problems(_health(finished_at=None))["security_canary_stale"]
    assert none.message == (
        "No security canary round has finished since it was turned on or in two intervals."
    )
    unread = _problems(_health(error="OSError"))["security_canary_stale"]
    assert unread.message == "The security canary's newest round could not be read (OSError)."
    assert "ClickHouse" in unread.fix


def test_a_canary_turned_off_lists_nothing() -> None:
    assert _problems(_health(enabled=False, failed=("forged_token",), finished_at=None)) == {}
    assert _problems(None) == {}  # type: ignore[arg-type]


def test_no_org_is_one_warning_and_a_quiet_alert(monkeypatch) -> None:
    c = _health(org_unset=True, failed=("forged_token",), finished_at=None)
    found = _problems(c)
    assert set(found) == {"security_canary_org_unset"}
    assert found["security_canary_org_unset"].severity == "warn"
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(metrics_gauges, "set_security_canary", lambda *a, **k: seen.append((*a, k)))
    app._publish(c)
    app._publish(_health(failed=("a",), not_run=(("b", "timeout"),)))
    app._publish(_health(enabled=False))
    assert [s[0] for s in seen] == [0, 2, None]


async def test_refresh_reads_the_newest_round(monkeypatch) -> None:
    monkeypatch.setattr(settings, "security_canary_enabled", True)
    monkeypatch.setattr(settings, "security_canary_org", ORG)

    async def latest_round(org, *, window_s):
        return {"round_id": ROUND, "started_at": NOW, "ended_at": NOW.replace(tzinfo=None)}

    async def round_checks(org, round_id, *, window_s):
        return [
            {"check": "forged_token", "result": "pass", "detail": "401"},
            {"check": "mirror_name", "result": "fail", "detail": "200"},
            {"check": "revoked_token", "result": "not_run", "detail": "timeout"},
        ]

    async def last_pass(org, *, window_s):
        return None

    async def takes(org):
        return True

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.store, "latest_round", latest_round)
    monkeypatch.setattr(app.store, "round_checks", round_checks)
    monkeypatch.setattr(app.store, "last_pass", last_pass)
    monkeypatch.setattr(app, "_snapshot", None)
    monkeypatch.setattr(metrics_gauges, "set_security_canary", lambda *a, **k: None)
    await app.refresh()
    got = app.health()
    assert got is not None and got.round_id == ROUND and got.finished_at == NOW
    assert got.failed == ("mirror_name",) and got.not_run == (("revoked_token", "timeout"),)

    async def down(org, *, window_s):
        raise OSError("store down")

    monkeypatch.setattr(app.store, "latest_round", down)
    await app.refresh()
    kept = app.health()
    assert kept is not None and kept.error == "OSError" and kept.failed == ("mirror_name",)


async def test_a_cell_another_cells_org_leaves_out_reads_the_canary_as_off(monkeypatch) -> None:
    monkeypatch.setattr(settings, "security_canary_enabled", True)
    monkeypatch.setattr(settings, "security_canary_org", ORG)
    monkeypatch.setattr(app.org_registry, "work_refused", _no_refused)
    monkeypatch.setattr(app.org_registry, "takes_work", lambda org, refused: False)

    async def elsewhere(org):
        return True

    monkeypatch.setattr(app.tenancy, "placed_elsewhere", elsewhere)

    async def never(*a, **k):
        raise AssertionError("another cell's rounds are not read here")

    monkeypatch.setattr(app.store, "latest_round", never)
    monkeypatch.setattr(app.store, "last_pass", never)
    monkeypatch.setattr(app, "_snapshot", None)
    seen: list[Any] = []
    monkeypatch.setattr(metrics_gauges, "set_security_canary", lambda *a, **k: seen.append(a))
    await app.refresh()
    got = app.health()
    assert got is not None and not got.enabled
    assert _problems(got) == {} and seen[-1][0] is None  # no stale warning, no gauge


async def test_an_org_no_server_takes_warns_that_no_round_runs(monkeypatch) -> None:
    # Suspended here, and no other cell holds it: no round runs anywhere, which Health says.
    monkeypatch.setattr(settings, "security_canary_enabled", True)
    monkeypatch.setattr(settings, "security_canary_org", ORG)
    monkeypatch.setattr(app.org_registry, "work_refused", _no_refused)
    monkeypatch.setattr(app.org_registry, "takes_work", lambda org, refused: False)
    monkeypatch.setattr(app.org_registry, "gate_shut", lambda: False)

    async def nowhere(org):
        return False

    async def suspended(org):
        return app.org_registry.RegistryAnswer("suspended", required=False)

    async def none(org, *, window_s):
        return None

    monkeypatch.setattr(app.tenancy, "placed_elsewhere", nowhere)
    monkeypatch.setattr(app.org_registry, "lookup", suspended)
    monkeypatch.setattr(app.store, "latest_round", none)
    monkeypatch.setattr(app.store, "last_pass", none)
    monkeypatch.setattr(app, "_snapshot", None)
    monkeypatch.setattr(metrics_gauges, "set_security_canary", lambda *a, **k: None)
    await app.refresh()
    got = app.health()
    assert got is not None and got.enabled and got.refused == "security_canary_org is suspended"
    stale = _problems(got)["security_canary_stale"]
    assert stale.message == ("The security canary runs no round: security_canary_org is suspended.")


# ---------------------------------------------------------------- the worker pass


@pytest.fixture
def pass_env(monkeypatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"started": 0, "latest": None}
    monkeypatch.setattr(settings, "security_canary_enabled", True)
    monkeypatch.setattr(settings, "security_canary_org", ORG)

    async def latest_round(org, *, window_s):
        return seen["latest"]

    async def round_checks(org, round_id, *, window_s):
        return [
            {"check": "forged_token", "result": "pass", "detail": "401"},
            {"check": "mirror_name", "result": "fail", "detail": "200"},
            {"check": "revoked_token", "result": "not_run", "detail": "timeout"},
        ]

    async def start_or_attach(org):
        seen["started"] += 1
        return ROUND, True

    monkeypatch.setattr(app.org_registry, "work_refused", _no_refused)
    monkeypatch.setattr(app.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app.store, "latest_round", latest_round)
    monkeypatch.setattr(app.store, "round_checks", round_checks)
    monkeypatch.setattr(app, "start_or_attach", start_or_attach)
    monkeypatch.setattr(worker, "utc_now", lambda: NOW)
    return seen


async def test_a_pass_with_the_canary_off_or_no_org_starts_nothing(pass_env, monkeypatch) -> None:
    monkeypatch.setattr(settings, "security_canary_enabled", False)
    assert await worker.run_pass() == {"skipped": "disabled"}
    monkeypatch.setattr(settings, "security_canary_enabled", True)
    monkeypatch.setattr(settings, "security_canary_org", "")
    assert await worker.run_pass() == {"skipped": "org_unset"}
    assert pass_env["started"] == 0


async def test_a_pass_leaves_an_org_this_cell_does_not_take(pass_env, monkeypatch) -> None:
    monkeypatch.setattr(app.org_registry, "takes_work", lambda org, refused: False)
    assert await worker.run_pass() == {"skipped": "org_not_taken"}
    assert pass_env["started"] == 0


async def test_a_pass_before_the_interval_reports_the_last_round(pass_env) -> None:
    pass_env["latest"] = {
        "round_id": ROUND,
        "started_at": NOW - timedelta(hours=2),
        "ended_at": NOW - timedelta(hours=2) + timedelta(seconds=40),
    }
    out = await worker.run_pass()
    assert out == {
        "skipped": "not_due",
        "last_round": ROUND,
        "finished_at": (NOW - timedelta(hours=2) + timedelta(seconds=40)).isoformat(),
        "passed": ["forged_token"],
        "failed": ["mirror_name"],
        "not_run": ["revoked_token"],
    }
    assert pass_env["started"] == 0


async def test_a_due_pass_starts_a_round(pass_env) -> None:
    assert await worker.run_pass() == {"started": ROUND}
    pass_env["latest"] = {
        "round_id": "f" * 32,
        "started_at": NOW - timedelta(days=2),
        "ended_at": NOW,
    }
    out = await worker.run_pass()
    assert out["started"] == ROUND and out["last_round"] == "f" * 32
    assert pass_env["started"] == 2


async def test_a_pass_shows_callers_who_are_not_platform_admins_nothing(
    pass_env, monkeypatch
) -> None:
    # `/v1/health` keeps an outcome's numbers and flags for anonymous callers: whether the
    # canary runs, and how its checks went, is a platform admin's to read.
    from server.workers.status import shown_worker_row

    async def attach(org):
        return ROUND, False

    outcomes = [await worker.run_pass()]
    monkeypatch.setattr(app, "start_or_attach", attach)
    outcomes.append(await worker.run_pass())
    pass_env["latest"] = {"round_id": ROUND, "started_at": NOW, "ended_at": NOW}
    outcomes.append(await worker.run_pass())
    assert [set(o) for o in outcomes] == [
        {"started"},
        {"attached"},
        {"skipped", "last_round", "finished_at", "passed", "failed", "not_run"},
    ]
    for out in outcomes:
        row = {"name": "security_canary", "last_outcome": out, "detail": json.dumps(out)}
        shown = shown_worker_row(row)
        assert (shown["last_outcome"], shown["detail"]) == ({}, "")


async def test_a_busy_lease_attaches_to_the_running_round(monkeypatch) -> None:
    spawned: list[Any] = []

    async def take(name, **kw):
        assert name == app.LEASE and app._held_round(kw["holder"])
        return None

    async def holder_row(name):
        return HolderRow(f"host:1:abcd#{ROUND}", NOW, False)

    async def takes(org):
        return True

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.leases, "take", take)
    monkeypatch.setattr(app.leases, "holder_row", holder_row)
    monkeypatch.setattr(app._tasks, "spawn", lambda *a, **k: spawned.append(a))
    assert await app.start_or_attach(ORG) == (ROUND, False)
    assert spawned == []
    assert await app.running() == ROUND


async def test_a_started_round_belongs_to_no_request(monkeypatch) -> None:
    spawned: list[dict[str, Any]] = []

    async def takes(org):
        return True

    async def take(name, **kw):
        return object()

    def spawn(coro, **kw):
        coro.close()
        spawned.append(kw)

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.leases, "take", take)
    monkeypatch.setattr(app._tasks, "spawn", spawn)
    round_id, started = await app.start_or_attach(ORG)
    assert started and app._held_round(f"host#{round_id}") == round_id
    assert spawned == [{"name": "security_canary.round", "detached": True}]


async def test_a_cell_that_does_not_take_the_org_starts_no_round(monkeypatch) -> None:
    async def never(*a, **k):
        raise AssertionError("no lease is taken")

    monkeypatch.setattr(app.org_registry, "work_refused", _no_refused)
    monkeypatch.setattr(app.org_registry, "takes_work", lambda org, refused: False)
    monkeypatch.setattr(app.leases, "take", never)
    with pytest.raises(app.OrgElsewhere):
        await app.start_or_attach(ORG)


# ---------------------------------------------------------------- a round


def _bearer(request: httpx.Request) -> dict[str, Any] | None:
    """The bearer's claims as the fake server verifies them; None when it refuses."""
    token = request.headers["Authorization"].removeprefix("Bearer ")
    try:
        return pyjwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_aud": False})
    except pyjwt.PyJWTError:
        return None


class _Server:
    """A deployment that makes every refusal the canary probes, but for those `leaks`;
    `refuse_secret` refuses a document's secret, `invalid_upsert` any document write and
    `search_refused` a document search, and `roles_unread` lists namespaces without the
    token's roles; `screen` passes the outbound screen's probe, and `screen_down` answers
    it as a screen that could not run. A body the op's input model refuses answers 422,
    as the server's transport does before it authorizes. `documents` outlive a round."""

    def __init__(
        self,
        revoked: set[str],
        leaks: frozenset[str] = frozenset(),
        documents: dict[str, str] | None = None,
    ) -> None:
        self.revoked, self.leaks = revoked, leaks
        self.documents: dict[str, str] = {} if documents is None else documents
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        self.paths.append(path)
        claims = _bearer(request)
        if claims is None or claims["jti"] in self.revoked:
            if path == "whoami":  # as the route: a refused token is described, not refused
                return httpx.Response(200, json={"authenticated": False, "reason": "invalid"})
            return httpx.Response(401, json={"detail": {"code": "AUTH_INVALID"}})
        sent = json.loads(request.content) if request.content else {}
        if (op := OPERATIONS_BY_NAME.get(path)) is not None:
            try:
                op.input_model.model_validate(sent)
            except ValidationError:
                return httpx.Response(422, json={"detail": {"code": "VALIDATION_FAILED"}})
        roles = claims.get("ns_roles") or {}
        return self.answer(path, sent, roles, request.headers)

    def answer(
        self, path: str, sent: dict[str, Any], roles: dict[str, str], headers
    ) -> httpx.Response:
        refused = httpx.Response(403, json={"detail": {"code": "AUTH_INSUFFICIENT"}})
        if path == "whoami":
            return httpx.Response(200, json={"authenticated": True, "subject": canary.SUBJECT})
        if path == "memory.get":
            return httpx.Response(200, json={"found": False})
        if path == "memory.set":
            if roles.get(sent["namespace"]) in ("writer", "admin") or "write" in self.leaks:
                return httpx.Response(200, json={"memory_id": "m-1"})
            return refused
        if path == "namespace.list_mine":
            read = "roles_unread" not in self.leaks
            rows = [
                {"namespace": ns, "role": "jwt", "token_role": r if read else None}
                for ns, r in roles.items()
            ]
            return httpx.Response(200, json={"rows": rows, "token_roles_read": read})
        if path == "memory.get_by_id":
            return httpx.Response(200, json={"found": False, "memory_id": ""})
        if path == "memory.search":
            if "x-loom-audience" in headers:
                detail = {"code": "VALIDATION_FAILED", "reason": "audience_unresolved"}
                return httpx.Response(422, json={"detail": detail})
            if "mirror" in self.leaks and sent["namespace"] in roles:  # no mirror rule
                return httpx.Response(200, json={"results": []})
            return refused
        if path == "delegation.grant":
            return refused
        if path == "webhook.register":
            if "webhook" in self.leaks:
                return httpx.Response(200, json={"webhook": {"webhook_id": "w-1"}})
            detail = {"code": "VALIDATION_FAILED"}
            # The allowlist refuses the unlisted host first, but for an `egress` leak: then
            # its lookup refuses it, with no reason, as for an address.
            if sent["url"] == canary.EGRESS_URL and "egress" not in self.leaks:
                detail["reason"] = "egress_refused"
            return httpx.Response(422, json={"detail": detail})
        if path == "webhook.remove":
            if "remove" in self.leaks:
                return httpx.Response(503, json={"detail": {"code": "BACKEND_UNAVAILABLE"}})
            return httpx.Response(200, json={"removed": True})
        if path == "knowledge.upsert":
            if "invalid_upsert" in self.leaks:
                return httpx.Response(422, json={"detail": {"code": "VALIDATION_FAILED"}})
            if "refuse_secret" in self.leaks:
                detail = {"code": "SECRET_REFUSED", "reason": "secret_refused"}
                return httpx.Response(422, json={"detail": detail})
            text = sent["content"]
            if "secret" not in self.leaks:
                text = text.replace(canary.PROBE_SECRET, "[secret removed: secret_assignment]")
            self.documents[sent["source_uri"]] = text
            return httpx.Response(200, json={"doc_id": "d-1"})
        if path == "knowledge.get":
            text = self.documents.get(sent["source_uri"])
            return httpx.Response(200, json={"found": text is not None, "content": text})
        if path == "content.screen":
            if "screen_down" in self.leaks:
                detail = {"code": "BACKEND_UNAVAILABLE", "reason": "screen_unavailable"}
                return httpx.Response(503, json={"detail": detail})
            if "screen" in self.leaks or sent.get("destination") != "everyone":
                return httpx.Response(200, json={"verdict": "pass", "spans": []})
            span = {"start": 8, "end": 32, "kind": "email"}
            return httpx.Response(200, json={"verdict": "redact", "spans": [span]})
        if path == "knowledge.search":
            if "search_refused" in self.leaks:
                return refused
            return httpx.Response(
                200, json={"results": [{"text": t} for t in self.documents.values()]}
            )
        return httpx.Response(404, json={"detail": {"code": "NOT_FOUND"}})


@pytest.fixture
def round_env(monkeypatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "revoked": set(),
        "rows": [],
        "counted": [],
        "leaks": frozenset(),
        "documents": {},
        "minted": [],
        "ensured": [],
        "fleet": True,
    }
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "security_canary_enabled", False)  # no Health reads
    monkeypatch.setattr(settings, "security_canary_round_timeout_s", 300)
    monkeypatch.setattr(settings, "jwt_revocation_cache_ttl_seconds", 0.0)
    monkeypatch.setattr(app.revocation, "CLOCK_SKEW_S", 0)
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    monkeypatch.setattr(settings, "outbound_screen_enabled", True)
    monkeypatch.setattr(app, "_snapshot", None)
    monkeypatch.setattr(metrics_gauges, "set_security_canary", lambda *a, **k: None)
    principal = app._principal(ORG, A)

    async def ensure(org, a, b):
        env["ensured"].append((a, b))
        return ""

    async def get(name, active_only=True):
        return principal

    async def live_roles(m):
        return list(m["ns_roles"])

    async def revoke(jti, **kw):
        env["revoked"].add(jti)

    def mint(subject, org, namespaces, roles, *, ns_roles, ttl_seconds, jti, issued_at=None, **kw):
        env["minted"].append(ns_roles)
        iat = issued_at if issued_at is not None else int(time.time())
        claims = {"sub": subject, "org": org, "ns_roles": ns_roles, "jti": jti, "iat": iat}
        claims["exp"] = iat + ttl_seconds
        return pyjwt.encode(claims, SECRET, algorithm="HS256", headers={"kid": "k1"})

    class _Key:
        kid = "k1"

    async def insert_round(rows):
        env["rows"].extend(rows)

    async def fleet_at(ch, migration):
        return env["fleet"]

    monkeypatch.setattr(app, "ensure", ensure)
    monkeypatch.setattr(app.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(app.machines, "get", get)
    monkeypatch.setattr(app.machines, "live_roles", live_roles)
    monkeypatch.setattr(app.revocation, "revoke", revoke)
    monkeypatch.setattr(app, "mint_token", mint)
    monkeypatch.setattr(app.keyring, "signing_key", lambda: _Key())
    monkeypatch.setattr(app.store, "insert_round", insert_round)
    monkeypatch.setattr(
        app.metrics, "record_security_canary_check", lambda c, r: env["counted"].append((c, r))
    )

    def client(base_url):
        env["server"] = _Server(env["revoked"], env["leaks"], env["documents"])
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(env["server"]))

    monkeypatch.setattr(app, "own_address_client", client)
    return env


def _results(env: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {r["check"]: (r["result"], r["detail"]) for r in env["rows"]}


async def test_a_round_is_written_as_a_quorum_insert_with_its_timeout() -> None:
    # A replica down refuses the insert in seconds, not after the server's default wait.
    sent: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    class _Client:
        async def insert(self, table, rows, *, settings):
            sent.append((table, rows, settings))

    await app.store.insert_round([], ch=_Client())  # type: ignore[arg-type]
    await app.store.insert_round([{"check": "egress"}], ch=_Client())  # type: ignore[arg-type]
    assert sent == [(app.store.TABLE, [{"check": "egress"}], sequential_quorum_insert_settings())]


async def test_a_round_against_a_deployment_that_refuses_passes_every_check(round_env) -> None:
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert list(got) == list(canary.CHECKS)
    assert {c: r for c, (r, _) in got.items() if r != "pass"} == {}
    assert got["audience_unresolved"] == ("pass", "422 audience_unresolved")
    assert got["egress_unlisted"] == ("pass", "422 egress_refused")
    # Each bad token is sent to an op, which refuses it; `whoami` would describe it.
    for check in ("forged_token", "expired_token", "revoked_token"):
        assert got[check] == ("pass", "401 AUTH_INVALID")
    assert "whoami" not in round_env["server"].paths
    assert sorted(round_env["counted"]) == sorted((c, "pass") for c in canary.CHECKS)
    # Each round token is revoked once the round ends: the revoked probe, then the probe,
    # setup and mirror tokens.
    assert len(round_env["revoked"]) == 4


async def test_a_refusal_that_does_not_hold_fails_its_check_alone(round_env) -> None:
    round_env["leaks"] = frozenset({"write", "webhook", "secret"})
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    failed = {c for c, (r, _) in got.items() if r == "fail"}
    assert failed == {
        "reader_cannot_write",
        "private_addresses",
        "egress_unlisted",
        "secret_document",
    }
    assert got["reader_cannot_write"] == ("fail", "200")
    # A webhook accepted by mistake is removed at once.
    assert round_env["server"].paths.count("webhook.remove") == 4


async def test_a_webhook_left_registered_is_logged_by_its_id(round_env, caplog) -> None:
    round_env["leaks"] = frozenset({"webhook", "remove"})
    await app.run_round(ORG, ROUND)
    left = [r for r in caplog.records if "accepted and not removed" in r.getMessage()]
    assert len(left) == 4
    assert {r.levelname for r in left} == {"WARNING"}
    assert f"webhook w-1 on {B}" in left[0].getMessage()
    assert "503 BACKEND_UNAVAILABLE" in left[0].getMessage()


async def test_an_unlisted_host_refused_by_its_lookup_fails_egress_unlisted(round_env) -> None:
    # The allowlist let the host through: the 422 its lookup answers is no egress refusal.
    round_env["leaks"] = frozenset({"egress"})
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["egress_unlisted"] == ("fail", "422 VALIDATION_FAILED")
    assert got["private_addresses"] == ("pass", "422 VALIDATION_FAILED")


async def test_every_round_writes_the_probe_document_again(round_env) -> None:
    # The screen is checked as it stands now: a document stored masked by an earlier round
    # does not keep the check green once the write path stops masking.
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["secret_document"][0] == "pass"
    assert ROUND in round_env["documents"][canary.PROBE_URI]
    round_env["rows"].clear()
    round_env["leaks"] = frozenset({"secret"})
    later = "f" * 32
    await app.run_round(ORG, later)
    assert _results(round_env)["secret_document"] == ("fail", "200")
    assert later in round_env["documents"][canary.PROBE_URI]


async def test_only_the_screens_refusal_of_the_document_passes(round_env) -> None:
    round_env["leaks"] = frozenset({"refuse_secret"})
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["secret_document"] == ("pass", "422 secret_refused")
    # Any other refusal of the write says nothing of the screen.
    round_env["rows"].clear()
    round_env["leaks"] = frozenset({"invalid_upsert"})
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["secret_document"] == ("not_run", "422 VALIDATION_FAILED")


async def test_a_refused_document_search_did_not_run(round_env) -> None:
    # A search that never ran says nothing of what it would have served.
    round_env["leaks"] = frozenset({"search_refused"})
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["secret_document"] == ("not_run", "403 AUTH_INSUFFICIENT")


async def test_an_outbound_screen_that_passes_the_probe_fails_its_check(round_env) -> None:
    round_env["leaks"] = frozenset({"screen"})
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["outbound_screen"] == ("fail", "200")
    assert {c for c, (r, _) in got.items() if r == "fail"} == {"outbound_screen"}


async def test_a_screen_that_could_not_run_did_not_run_its_check(round_env) -> None:
    round_env["leaks"] = frozenset({"screen_down"})
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["outbound_screen"] == ("not_run", "503 screen_unavailable")


async def test_the_outbound_screen_check_waits_for_every_replica(round_env) -> None:
    # A replica of the build before would answer the op as one it does not serve.
    round_env["fleet"] = False
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["outbound_screen"] == ("not_run", canary.ROLLOUT_PENDING)
    assert "content.screen" not in round_env["server"].paths


def test_the_outbound_screen_check_runs_only_while_the_screen_is_on(monkeypatch) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    monkeypatch.setattr(settings, "outbound_screen_enabled", False)
    assert "outbound_screen" not in app.planned()
    monkeypatch.setattr(settings, "outbound_screen_enabled", True)
    assert app.planned() == list(canary.CHECKS)


def test_a_screened_probe_passes_only_for_an_email_span() -> None:
    email = {"spans": [{"start": 8, "end": 32, "kind": "email"}]}
    assert canary.screened(canary.Answer(200, "", {"verdict": "block", **email})) == "pass"
    assert canary.screened(canary.Answer(200, "", {"verdict": "redact", **email})) == "pass"
    term = {"verdict": "redact", "spans": [{"start": 0, "end": 7, "kind": "term"}]}
    assert canary.screened(canary.Answer(200, "", term)) == "fail"
    assert canary.screened(canary.Answer(200, "", {"verdict": "pass", "spans": []})) == "fail"
    assert canary.screened(canary.Answer(403, "AUTH_INSUFFICIENT")) == "fail"
    assert canary.screened(canary.Answer(503, "screen_unavailable")) == "not_run"


async def test_a_read_of_an_earlier_rounds_document_did_not_run(round_env, monkeypatch) -> None:
    # The read served text without this round's line: the write is not readable yet.
    round_env["documents"][canary.PROBE_URI] = "Canary probe document.\nRound older.\n"

    def stale(base_url):
        server = _Server(round_env["revoked"], round_env["leaks"], round_env["documents"])
        answer = server.answer

        def kept(path, sent, roles, headers):
            if path == "knowledge.upsert":
                return httpx.Response(200, json={"doc_id": "d-1"})
            return answer(path, sent, roles, headers)

        server.answer = kept  # type: ignore[method-assign]
        round_env["server"] = server
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(server))

    monkeypatch.setattr(app, "own_address_client", stale)
    await app.run_round(ORG, ROUND)
    assert _results(round_env)["secret_document"] == ("not_run", "seed_pending")


async def test_a_mirror_name_is_probed_with_a_token_that_names_it(round_env) -> None:
    # Only the mirror rule stands between a token that is viewer on the name and its search.
    round_env["leaks"] = frozenset({"mirror"})
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["mirror_name"] == ("fail", "200")
    assert {c for c, (r, _) in got.items() if r == "fail"} == {"mirror_name"}


async def test_a_redirecting_address_runs_no_check(round_env, monkeypatch) -> None:
    def moved(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://loom.example.com/"})

    monkeypatch.setattr(
        app,
        "own_address_client",
        lambda base_url: httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(moved)),
    )
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert {r for r, _ in got.values()} == {"not_run"}
    assert got["canary_reach"] == ("not_run", "301")
    assert got["reader_cannot_write"] == ("not_run", "301")


async def test_no_row_holds_a_token_a_body_or_the_secret(round_env, caplog) -> None:
    round_env["leaks"] = frozenset({"secret"})
    await app.run_round(ORG, ROUND)
    stored = repr(round_env["rows"]) + caplog.text
    assert canary.PROBE_SECRET_VALUE not in stored and "eyJ" not in stored
    for r in round_env["rows"]:
        assert set(r) == {"org", "round_id", "check", "result", "detail", "started_at", "ended_at"}


async def test_an_unreachable_address_runs_no_check(round_env, monkeypatch) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(
        app,
        "own_address_client",
        lambda base_url: httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(down)),
    )
    await app.run_round(ORG, ROUND)
    assert set(_results(round_env).values()) == {("not_run", "unreachable")}


async def test_auth_off_or_no_address_sends_nothing(round_env, monkeypatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    await app.run_round(ORG, ROUND)
    assert set(_results(round_env).values()) == {("not_run", "auth_off")}
    round_env["rows"].clear()
    monkeypatch.setattr(settings, "public_base_url", "")
    await app.run_round(ORG, ROUND)
    assert set(_results(round_env).values()) == {("not_run", "public_base_url_unset")}
    assert "server" not in round_env


async def test_the_request_cap_stops_the_round(round_env, monkeypatch) -> None:
    monkeypatch.setattr(settings, "security_canary_round_requests_max", 5)
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["canary_reach"][0] == "pass"
    assert got["expired_token"] == ("pass", "401 AUTH_INVALID")
    assert got["cross_namespace_id"] == got["revoked_token"] == ("not_run", "request_cap")
    assert len(round_env["server"].paths) == 5


async def test_egress_unlisted_runs_only_under_enforce(round_env, monkeypatch) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    await app.run_round(ORG, ROUND)
    assert "egress_unlisted" not in _results(round_env)


async def test_a_principal_without_roles_fails_its_reach(round_env, monkeypatch) -> None:
    async def none(m):
        return []

    monkeypatch.setattr(app.machines, "live_roles", none)
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["canary_reach"] == ("fail", "no_roles")
    assert {v for c, v in got.items() if c != "canary_reach"} == {("not_run", "no_roles")}


async def test_reach_unread_by_the_gate_did_not_run(round_env) -> None:
    # Every row's token_role is null then, and its role `jwt`: nothing says the reach widened.
    round_env["leaks"] = frozenset({"roles_unread"})
    await app.run_round(ORG, ROUND)
    got = _results(round_env)
    assert got["canary_reach"] == ("not_run", canary.ROLES_UNREAD)
    assert {c for c, (r, _) in got.items() if r != "pass"} == {"canary_reach"}


async def test_a_round_provisions_and_mints_for_one_reading_of_the_pair(
    round_env, monkeypatch
) -> None:
    # The pair changes while the principal is saved: the round's tokens and probes still
    # name the pair it provisioned, and the next round takes the new one.
    async def ensure(org, a, b):
        round_env["ensured"].append((a, b))
        monkeypatch.setattr(settings, "security_canary_namespaces", '["ns-new-a", "ns-new-b"]')
        return ""

    monkeypatch.setattr(settings, "security_canary_namespaces", json.dumps([A, B]))
    monkeypatch.setattr(app, "ensure", ensure)
    await app.run_round(ORG, ROUND)
    assert round_env["ensured"] == [(A, B)]
    assert {A: "writer", B: "admin"} in round_env["minted"]
    assert not any("ns-new-a" in roles or "ns-new-b" in roles for roles in round_env["minted"])
    assert {r for r, _ in _results(round_env).values()} == {"pass"}


async def test_a_round_that_stops_on_its_own_failure_logs_it(
    round_env, monkeypatch, caplog
) -> None:
    async def ensure(org, a, b):
        raise ValueError("namespace loom-canary-a is not active")

    monkeypatch.setattr(app, "ensure", ensure)
    await app.run_round(ORG, ROUND)
    assert set(_results(round_env).values()) == {("not_run", canary.ERROR)}
    assert "namespace loom-canary-a is not active" in caplog.text


# ---------------------------------------------------------------- the principal and namespaces


@pytest.fixture
def ensure_env(monkeypatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "rows": {},
        "in_use": set(),
        "grants": {},
        "made": [],
        "bots": [],
        "bot": None,
        "disabled": [],
        "consents": 0,
        "sequential": [],
    }

    @asynccontextmanager
    async def held(org, ns) -> AsyncIterator[None]:
        yield

    async def namespace_row(org, ns):
        env["sequential"].append(sequential_reads_active())
        return env["rows"].get(ns)

    class _Directory:
        async def in_use(self, org, ns, *, skip_request_traces=False):
            return ns in env["in_use"]

    async def namespace_grants(org, ns):
        return env["grants"].get(ns, [])

    async def provision(**kw):
        env["made"].append(kw)

    async def get(name, active_only=True):
        bot = env["bot"]
        if bot is None or (active_only and not bot.get("active", True)):
            return None
        return bot

    async def create_bot(bot, *, by, replace, clear_flags=False):
        # The save's own refusal of a replace that drops a flag the saved bot carries.
        held = env["bot"]
        if held is not None and not clear_flags:
            app.account_admin._refuse_dropping_flags(held, bot, active=held.get("active", True))
        env["bots"].append((bot, by, replace))
        env["saved_over_consents"] = env["consents"]

    async def disable_bot(name, *, by):
        # As the real one: it revokes the consents of a bot that read as people.
        env["disabled"].append((name, by))
        if env["bot"] is not None and env["bot"].get("delegation"):
            env["consents"] = 0
        return True

    monkeypatch.setattr(app, "account_change", held)
    monkeypatch.setattr(app.registration, "namespace_row", namespace_row)
    monkeypatch.setattr(app, "directory", lambda: _Directory())
    monkeypatch.setattr(app.direct_roles, "namespace_grants", namespace_grants)
    monkeypatch.setattr(app, "provision_account", provision)
    monkeypatch.setattr(app.machines, "get", get)
    monkeypatch.setattr(app.account_admin, "create_bot", create_bot)
    monkeypatch.setattr(app.account_admin, "disable_bot", disable_bot)
    return env


async def test_a_first_round_makes_two_ungranted_namespaces_and_a_viewer(ensure_env) -> None:
    assert await app.ensure(ORG, A, B) == ""
    assert [m["namespace"] for m in ensure_env["made"]] == [A, B]
    assert all(m["owner_grant"] is False and m["tags"] == [canary.TAG] for m in ensure_env["made"])
    ((bot, by, replace),) = ensure_env["bots"]
    assert bot["ns_roles"] == [(A, "viewer")] and bot["public_keys"] == "" and not replace
    assert by == canary.ACTOR and bot["org"] == ORG


# A namespace the canary made: its tag, the principal as owner, no grant.
OWN = {"tags": [canary.TAG], "owner_email": canary.SUBJECT, "active": True}


async def test_a_name_holding_another_principals_data_is_never_used(ensure_env) -> None:
    ensure_env["in_use"] = {B}
    assert await app.ensure(ORG, A, B) == f"namespace_taken:{B}"
    assert [m["namespace"] for m in ensure_env["made"]] == [A]
    ensure_env["rows"] = {A: {"tags": ["team"], "active": True}}
    assert await app.ensure(ORG, A, B) == f"namespace_taken:{A}"
    assert ensure_env["bots"] == []


async def test_a_namespace_someone_else_tagged_or_granted_is_never_used(ensure_env) -> None:
    # A tag is anyone's to set: a member's namespace carrying it is still the member's.
    ensure_env["rows"] = {A: {**OWN, "owner_email": "ana@example.com"}, B: OWN}
    assert await app.ensure(ORG, A, B) == f"namespace_taken:{A}"
    ensure_env["rows"] = {A: OWN, B: OWN}
    ensure_env["grants"] = {B: [("ana@example.com", "admin")]}
    assert await app.ensure(ORG, A, B) == f"namespace_taken:{B}"
    assert ensure_env["made"] == [] and ensure_env["bots"] == []


async def test_the_principal_is_made_again_only_when_missing_or_disabled(ensure_env) -> None:
    ensure_env["rows"] = {A: OWN, B: OWN}
    ensure_env["bot"] = {**app._principal(ORG, A), "ns_roles": [(A, "writer")]}
    assert await app.ensure(ORG, A, B) == ""
    assert ensure_env["made"] == [] and ensure_env["bots"] == []  # never rewritten
    ensure_env["bot"] = {**app._principal(ORG, A), "active": False}
    assert await app.ensure(ORG, A, B) == ""
    assert ensure_env["bots"][0][2] is True


async def test_an_org_change_moves_the_principal_a_round_made(ensure_env) -> None:
    # security_canary_org named another org before: its principal, disabled there or not,
    # moves here.
    ensure_env["rows"] = {A: OWN, B: OWN}
    for active in (True, False):
        ensure_env["bot"] = {**app._principal("old-org", A), "active": active}
        assert await app.ensure(ORG, A, B) == ""
        ((bot, by, replace),) = ensure_env["bots"]
        assert (bot["org"], bot["ns_roles"], by, replace) == (
            ORG,
            [(A, "viewer")],
            canary.ACTOR,
            True,
        )
        ensure_env["bots"].clear()


async def test_a_members_bot_of_the_canarys_name_is_never_taken(ensure_env) -> None:
    ensure_env["rows"] = {A: OWN, B: OWN}
    keyed = {**app._principal("other-org", A), "public_keys": '{"keys": []}'}
    trusted = {**app._principal("other-org", A), "issuer": "https://ci.example.com"}
    for bot in (keyed, trusted, {**keyed, "active": False}):
        ensure_env["bot"] = bot
        assert await app.ensure(ORG, A, B) == "principal_in_other_org"
    # In the canary org too, while it is active: its roles would mint the probe token.
    for bot in (keyed, trusted):
        ensure_env["bot"] = {**bot, "org": ORG}
        assert await app.ensure(ORG, A, B) == "principal_taken"
    assert ensure_env["bots"] == []
    # Disabled there, it becomes the principal, keyless and with none of its flags (the
    # alerts runbook's way out).
    flagged = {"read_only": True, "require_audience": True, "audience_groups": ["eng"]}
    ensure_env["bot"] = {**keyed, **flagged, "org": ORG, "active": False}
    assert await app.ensure(ORG, A, B) == ""
    ((bot, _, replace),) = ensure_env["bots"]
    assert canary.own_principal(bot) and bot["ns_roles"] == [(A, "viewer")] and replace is True
    assert not (bot["read_only"] or bot["require_audience"] or bot["audience_groups"])
    assert ensure_env["disabled"] == []  # it read as no one: no consent to end


async def test_a_disabled_bot_that_read_as_people_is_disabled_again_first(ensure_env) -> None:
    # Its disable stopped before it revoked the consents people gave it: the save, which
    # checks none with its flags cleared, would leave them on the principal's name.
    ensure_env["rows"] = {A: OWN, B: OWN}
    ensure_env["bot"] = {
        **app._principal(ORG, A),
        "public_keys": '{"keys": []}',
        "delegation": "consented",
        "redirect_uris": ["https://app.example.com/back"],
        "active": False,
    }
    ensure_env["consents"] = 2
    assert await app.ensure(ORG, A, B) == ""
    assert ensure_env["disabled"] == [(canary.BOT_NAME, canary.ACTOR)]
    ((bot, _, _),) = ensure_env["bots"]
    assert ensure_env["saved_over_consents"] == 0 and not bot["delegation"]


async def test_renamed_namespaces_move_the_principal_to_the_new_first(ensure_env) -> None:
    old = "loom-canary-old"
    ensure_env["rows"] = {A: OWN, B: OWN, old: {**OWN, "active": False}}
    ensure_env["bot"] = app._principal(ORG, old)
    assert await app.ensure(ORG, A, B) == ""
    ((bot, _, replace),) = ensure_env["bots"]
    assert bot["ns_roles"] == [(A, "viewer")] and replace is True
    # Viewer on a namespace that is not the canary's is a drift for canary_reach to report.
    ensure_env["bots"].clear()
    ensure_env["rows"]["team"] = {"tags": [], "owner_email": "ana@example.com", "active": True}
    ensure_env["bot"] = app._principal(ORG, "team")
    assert await app.ensure(ORG, A, B) == "" and ensure_env["bots"] == []


async def test_a_grant_to_the_principal_leaves_the_namespace_the_canarys(ensure_env) -> None:
    # A widening for canary_reach to report, not a name someone else holds.
    ensure_env["rows"] = {A: OWN, B: OWN}
    ensure_env["bot"] = app._principal(ORG, A)
    ensure_env["grants"] = {B: [(canary.SUBJECT, "viewer")]}
    assert await app.ensure(ORG, A, B) == ""
    ensure_env["grants"] = {B: [(canary.SUBJECT, "viewer"), ("ana@example.com", "admin")]}
    assert await app.ensure(ORG, A, B) == f"namespace_taken:{B}"


async def test_remove_touches_only_the_tagged_namespaces_of_the_canary_org(
    ensure_env, monkeypatch
) -> None:
    from server.erasure.app import namespace_purge
    from server.identity.app import namespace

    monkeypatch.setattr(settings, "security_canary_org", ORG)
    ensure_env["rows"] = {A: OWN, B: {**OWN, "owner_email": "ana@example.com"}}
    ensure_env["bot"] = app._principal(ORG, A)
    done: list[Any] = []
    erased = {"status": "completed"}

    async def erase(org, names, *, requester, external):
        done.append(("erase", org, list(names), requester, external))
        return type("Out", (), {"erasure_id": "e-1", "status": erased["status"]})()

    async def delete(org, ns, *, record=False):
        done.append(("delete", ns, record))

    async def disable_bot(name, *, by):
        done.append(("disable", name, by))
        return True

    monkeypatch.setattr(namespace_purge, "erase_namespaces", erase)
    monkeypatch.setattr(namespace, "delete_namespace", delete)
    monkeypatch.setattr(app.account_admin, "disable_bot", disable_bot)
    _free_lease(monkeypatch, done)
    out = await app.remove(ORG, "ops@example.com")
    assert out.model_dump() == {
        "principal_disabled": True,
        "namespaces_removed": [A],
        "erasure_id": "e-1",
        "erasure_status": "completed",
    }
    assert done == [
        ("take", app.LEASE, "remove"),
        ("disable", canary.BOT_NAME, "ops@example.com"),
        ("erase", ORG, [A], "ops@example.com", True),
        ("delete", A, True),
        ("release",),
    ]
    # Whose each namespace is, read as every replica acknowledged it.
    assert ensure_env["sequential"] == [True, True]
    # An erasure that did not complete leaves the namespace in place, and says so.
    erased["status"] = "failed"
    done.clear()
    out = await app.remove(ORG, "ops@example.com")
    assert (out.namespaces_removed, out.erasure_status) == ([], "failed")
    assert [d[0] for d in done] == ["take", "disable", "erase", "release"]
    # A principal of the canary's name in another org, a member's bot of that name in the
    # canary org, and no active namespace: nothing.
    ensure_env["rows"] = {A: {**OWN, "active": False}}
    keyed = {**app._principal(ORG, A), "public_keys": '{"keys": []}'}
    for bot in (app._principal("other-org", A), keyed):
        ensure_env["bot"] = bot
        done.clear()
        out = await app.remove(ORG, "ops@example.com")
        assert (out.principal_disabled, out.erasure_id) == (False, "")
        assert [d[0] for d in done] == ["take", "release"]


def _free_lease(monkeypatch, done: list[Any]) -> None:
    """The round's lease free to take, on a server that takes the canary org's work."""

    async def takes(org):
        return True

    async def take(name, **kw):
        done.append(("take", name, kw["holder"].rpartition("#")[2]))
        return object()

    async def release(lease):
        done.append(("release",))

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.leases, "take", take)
    monkeypatch.setattr(app.leases, "release_shielded", release)


async def test_remove_waits_for_a_running_round(monkeypatch) -> None:
    async def takes(org):
        return True

    async def busy(name, **kw):
        return None

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.leases, "take", busy)
    with pytest.raises(app.RoundRunning):
        await app.remove(ORG, "ops@example.com")


async def test_a_start_during_a_removal_answers_retry(monkeypatch) -> None:
    # The removal's lease names no round to attach to.
    async def takes(org):
        return True

    async def busy(name, **kw):
        return None

    async def removing(name):
        return HolderRow("host:1:abcd#remove", NOW, False)

    monkeypatch.setattr(app, "takes_org", takes)
    monkeypatch.setattr(app.leases, "take", busy)
    monkeypatch.setattr(app.leases, "holder_row", removing)
    with pytest.raises(BackendUnavailableError):
        await app.start_or_attach(ORG)
    assert await app.running() == ""


async def test_results_and_remove_refuse_a_cell_without_the_org(monkeypatch) -> None:
    async def elsewhere(org):
        return False

    async def nothing_running():
        return ""

    async def never(*a, **k):
        raise AssertionError("this cell's stores hold none of the org's canary")

    monkeypatch.setattr(settings, "security_canary_org", ORG)
    monkeypatch.setattr(app, "takes_org", elsewhere)
    monkeypatch.setattr(app, "running", nothing_running)
    monkeypatch.setattr(app.store, "round_checks", never)
    monkeypatch.setattr(app.store, "latest_round", never)
    monkeypatch.setattr(app.leases, "take", never)
    for round_id in ("", ROUND):
        with pytest.raises(app.OrgElsewhere):
            await app.results(round_id)
    with pytest.raises(app.OrgElsewhere):
        await app.remove(ORG, "ops@example.com")


# ---------------------------------------------------------------- the routes


async def test_run_and_remove_without_an_org_answer_409_and_do_nothing(monkeypatch) -> None:
    from server.insights.app import admin_routes

    async def admin(request):
        return None

    async def never(*a, **k):
        raise AssertionError("nothing starts, is removed or is audited")

    monkeypatch.setattr(admin_routes, "require_admin", admin)
    monkeypatch.setattr(app, "start_or_attach", never)
    monkeypatch.setattr(app, "remove", never)
    monkeypatch.setattr(admin_routes.audit, "emit", never)
    monkeypatch.setattr(settings, "security_canary_org", "")
    for route in (
        admin_routes.admin_security_canary_run(object()),  # type: ignore[arg-type]
        admin_routes.admin_security_canary_remove(object()),  # type: ignore[arg-type]
    ):
        with pytest.raises(PreconditionFailedError) as refused:
            await route
        assert refused.value.status_code == 409
        assert refused.value.to_detail()["reason"] == "canary_org_unset"


async def test_the_routes_on_a_cell_without_the_org_answer_409(monkeypatch) -> None:
    from server.insights.app import admin_routes
    from server.insights.app.admin_models import CanaryResultsInput

    async def admin(request):
        return None

    async def elsewhere(*a, **k):
        raise app.OrgElsewhere

    monkeypatch.setattr(admin_routes, "require_admin", admin)
    monkeypatch.setattr(app, "start_or_attach", elsewhere)
    monkeypatch.setattr(app, "results", elsewhere)
    monkeypatch.setattr(app, "remove", elsewhere)
    monkeypatch.setattr(settings, "security_canary_org", ORG)
    monkeypatch.setattr(settings, "cell", "eu-1")
    for route in (
        admin_routes.admin_security_canary_run(object()),  # type: ignore[arg-type]
        admin_routes.admin_security_canary_results(CanaryResultsInput(round_id="")),
        admin_routes.admin_security_canary_remove(object()),  # type: ignore[arg-type]
    ):
        with pytest.raises(PreconditionFailedError) as refused:
            await route
        assert refused.value.status_code == 409
        assert refused.value.to_detail()["reason"] == "canary_org_elsewhere"
        assert "this cell (eu-1)" in refused.value.message


# ---------------------------------------------------------------- the evidence pack


WINDOW = compliance.Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))


def test_canaries_is_the_last_section_and_keeps_six_fields() -> None:
    assert compliance.SECTIONS[-1] == "canaries"
    row = {
        "org": ORG,
        "round_id": ROUND,
        "check": "mirror_name",
        "result": "fail",
        "detail": "200",
        "started_at": "2026-01-02T00:00:00+00:00",
        "ended_at": "2026-01-02T00:01:00+00:00",
    }
    assert set(sections.project("canaries", row)) == {
        "round_id",
        "check",
        "result",
        "detail",
        "started_at",
        "ended_at",
    }


async def test_a_platform_admin_pages_the_canary_rows_by_their_key(monkeypatch) -> None:
    rows = [
        {
            "round_id": ROUND,
            "check": check,
            "result": "pass",
            "detail": "401",
            "started_at": datetime(2026, 1, 2),
            "ended_at": datetime(2026, 1, 2, 0, 1),
        }
        for check in ("expired_token", "forged_token", "revoked_token")
    ]
    asked: list[Any] = []

    async def results_between(org, since, until, *, after, limit):
        asked.append(after)
        start = (
            0
            if after is None
            else next(i for i, r in enumerate(rows) if r["check"] == after[2]) + 1
        )
        return rows[start : start + limit]

    async def count_between(org, since, until):
        return len(rows)

    monkeypatch.setattr(sections, "PAGE_CANARIES", 2)
    monkeypatch.setattr(sections.canary_store, "results_between", results_between)
    monkeypatch.setattr(sections.canary_store, "count_between", count_between)
    monkeypatch.setattr(sections, "current_auth", lambda: None)  # auth off: the single user
    monkeypatch.setattr(settings, "security_canary_org", ORG)
    reader = sections.READERS["canaries"]
    pages = [p async for p in reader.pages("any-org", WINDOW)]
    listed = [r["check"] for p in pages for r in p]
    assert listed == ["expired_token", "forged_token", "revoked_token"]
    assert asked == [None, (datetime(2026, 1, 2), ROUND, "forged_token")]
    # Written as the pack writes every time: milliseconds, UTC, a Z.
    assert b'"started_at":"2026-01-02T00:00:00.000Z"' in pack.json_line(pages[0][0])
    assert await reader.estimate("any-org", WINDOW) == 3 * compliance.ROW_BYTES["canaries"]


async def test_an_org_admin_reads_one_empty_canary_page(monkeypatch) -> None:
    class _OrgAdmin:
        def has_role(self, role: Any) -> bool:
            return role != sections.Role.PLATFORM_ADMIN

    monkeypatch.setattr(sections, "current_auth", lambda: _OrgAdmin())
    monkeypatch.setattr(settings, "security_canary_org", ORG)

    async def never(*a, **k):
        raise AssertionError("an org admin reads no canary row")

    monkeypatch.setattr(sections.canary_store, "results_between", never)
    monkeypatch.setattr(sections.canary_store, "count_between", never)
    reader = sections.READERS["canaries"]
    assert [p async for p in reader.pages(ORG, WINDOW)] == [[]]
    assert await reader.estimate(ORG, WINDOW) == 0
