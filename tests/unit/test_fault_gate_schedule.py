"""The fault gate's schedule (scripts/gates/testsupport/fault_gate/schedule.py): one seed
gives one op sequence and one timeline per profile, every fault heals before the next
starts, the phases keep the order the faults depend on, the budgets fit the job, each
profile runs only the faults its mode has, the content profile runs each registered content
case, and setup's worker rule holds every enabled worker's pass deadline at 900 s under each
profile's settings. A hosted rung offers its row's load (rungs.py) over orgs each run names
anew, names a phase short of that load or a cell short of its documents, and is refused
without a row or its timed budgets, and the hosted timeline heals every fault in turn."""

from __future__ import annotations

import itertools
from dataclasses import replace

import pytest
import yaml

from scripts.gates.testsupport.fault_gate import cases, oracle, rungs, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    ClickHouseDeployment,
    PostgresDeployment,
)
from server.core import paths
from server.settings import Settings, settings
from server.workers import registry


def _steps(profile: str = "postgres", seed: int = 7) -> list[tuple[str, schedule.Step]]:
    if profile == "hosted":
        return [(p.name, s) for p in schedule.hosted(seed, 30.0, 30) for s in p.steps]
    return [(p.name, s) for p in schedule.timeline(seed, profile) for s in p.steps]


def _phase(profile: str, name: str) -> schedule.Phase:
    (phase,) = [p for p in schedule.timeline(7, profile) if p.name == name]
    return phase


def test_one_seed_gives_one_op_sequence_and_one_timeline() -> None:
    for org in schedule.ORGS:
        for kind in ("write", "read"):
            first = list(itertools.islice(schedule.ops(11, org, kind), 200))
            assert first == list(itertools.islice(schedule.ops(11, org, kind), 200))
    for profile in schedule.PROFILES:
        assert schedule.timeline(11, profile) == schedule.timeline(11, profile)
    assert list(itertools.islice(schedule.ops(11, "fg-a", "write"), 50)) != list(
        itertools.islice(schedule.ops(12, "fg-a", "write"), 50)
    )


@pytest.mark.parametrize("profile", [*schedule.PROFILES, "hosted"])
def test_every_fault_heals_and_no_two_overlap(profile: str) -> None:
    open_fault = ""
    for phase, step in _steps(profile):
        if step.opens:
            assert not open_fault, f"{step.opens} opens while {open_fault} holds ({phase})"
            open_fault = step.opens
        if step.closes:
            assert step.closes == open_fault, f"{phase}: {step.closes} heals what is not open"
            open_fault = ""
        if step.name in ("quiesce", "oracle", "leakage"):
            assert not open_fault, f"{step.name} runs while {open_fault} holds"
    assert not open_fault
    opened = {s.opens for _, s in _steps(profile) if s.opens}
    assert opened == {s.closes for _, s in _steps(profile) if s.closes}


@pytest.mark.parametrize("profile", schedule.PROFILES)
def test_steps_keep_their_order_in_time(profile: str) -> None:
    """A step with no time runs as soon as the one before it ends; the timed ones are in
    order, so none waits on a time already behind it."""
    for phase in schedule.timeline(7, profile):
        times = [s.at_s for s in phase.steps if s.at_s]
        assert times == sorted(times), phase.name


def test_the_leakage_run_precedes_f4_with_b_and_c_off_for_it() -> None:
    names = [p.name for p in schedule.timeline(7, "postgres")]
    assert names.index("leakage") < names.index("F4")
    steps = [(s.name, dict(s.args)) for s in _phase("postgres", "leakage").steps]
    assert steps == [
        ("restart_bc", {"workers": "off"}),
        ("leakage", {}),
        ("restart_bc", {"workers": "auto"}),
    ]


def test_f1b_rebuilds_the_standby_before_its_reconcile() -> None:
    names = [s.name for s in _phase("postgres", "F1b").steps]
    order = ["stop_loom", "wait_two_terms", "read_replay_point", "rebuild_standby", "reconcile"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    assert names.index("start_loom") == len(names) - 1


def test_f3_keeps_its_sender_stopped_two_lane_ttls_from_its_stop() -> None:
    """The stop waits for a held insert first, so the time counts from the stop."""
    (step,) = [s for s in _phase("postgres", "F3").steps if s.name == "cont_sender"]
    assert step.at_s == 0 and step.args == {"stopped_s": 2 * schedule.LANE_TTL_S}


@pytest.mark.parametrize("profile", ["postgres", "clickhouse"])
def test_f4_turns_compaction_on_once_org_d_left_its_wait_never_on_a_time(profile: str) -> None:
    (step,) = [s for s in _phase(profile, "F4").steps if s.name == "restart_bc_reclaim"]
    assert step.after == "org_d_left_wait" and step.at_s == 0


@pytest.mark.parametrize(
    ("profile", "minutes"),
    [("postgres", 173), ("clickhouse", 157), ("lite", 58), ("content", 87)],
)
def test_the_phase_budgets_fit_the_job_timeout(profile: str, minutes: float) -> None:
    total = schedule.total_budget_min(schedule.timeline(7, profile))
    assert total == minutes and total < schedule.JOB_TIMEOUT_MIN[profile]


def test_each_profile_has_a_job_with_its_timeout_and_profile() -> None:
    """The replicated profiles are entries of one matrix job, each with its timeout; Lite
    has a job of its own. Until a content case is registered, the content profile runs its
    self-check alone, in a job of its own that runs only on a pull request, with the
    replicated job's steps."""
    workflow = yaml.safe_load((paths.REPO_ROOT / ".github/workflows/fault-gate.yml").read_text())
    jobs = workflow["jobs"]
    replicated, lite = jobs["replicated"], jobs["lite"]
    matrices = [replicated]
    if cases.CASES:
        assert "content" not in jobs
    else:
        content = jobs["content"]
        assert content["if"] == "github.event_name == 'pull_request'"
        assert (content["env"], content["steps"]) == (replicated["env"], replicated["steps"])
        matrices.append(content)
    entries = [e for job in matrices for e in job["strategy"]["matrix"]["include"]]
    timeouts = {e["profile"]: e["timeout"] for e in entries}
    assert all(job["timeout-minutes"] == "${{ matrix.timeout }}" for job in matrices)
    assert any('--profile "$PROFILE"' in s.get("run", "") for s in replicated["steps"])
    assert any("--profile lite" in s.get("run", "") for s in lite["steps"])
    assert {**timeouts, "lite": lite["timeout-minutes"]} == schedule.JOB_TIMEOUT_MIN


def test_each_profile_covers_the_faults_its_timeline_opens_and_its_oracles_checks() -> None:
    assert schedule.cases("content") == {"I1", "I2", "I3", "I4", "R"}
    assert schedule.cases("postgres") == set(schedule.CASES) - {"I4"}
    assert schedule.cases("clickhouse") == {
        *("F2", "F4", "F5", "F6", "F8a", "F8b"),
        *("I1", "I2", "I3", "R"),
    }
    assert schedule.cases("lite") == {"F5", "I1", "I2", "I3"}
    assert schedule.erased_during("postgres") == ("F1a", "F2", "F3", "F8a")
    assert schedule.erased_during("clickhouse") == ("F2", "F8a")
    assert schedule.erased_during("lite") == ("F5",)
    assert schedule.erased_during("content") == ()


def test_the_content_timeline_runs_each_registered_case_between_preload_and_quiesce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setup, which starts the shards too, the preload, each registered content case's phase,
    then the quiesce and the oracle, the leakage file as the postgres profile runs it and the
    oracle again; none of the gate's own faults."""
    after = ("quiesce", "oracle 1", "leakage", "oracle 2", "teardown")
    registered = [case.phase.name for case in cases.CASES.values()]
    names = [p.name for p in schedule.timeline(7, "content")]
    assert names == ["setup", "preload", *registered, *after]
    assert _phase("content", "leakage") == _phase("postgres", "leakage")
    phase = schedule.Phase("warm-up-killed", 6, (schedule.Step("kill_warmer"),))
    case = cases.Case(
        "warm-up-killed", "resident-vector-search", "a warm-up killed", ("process",), phase
    )
    monkeypatch.setattr(cases, "CASES", cases.registry((case,)))
    content = schedule.timeline(7, "content")
    assert [p.name for p in content] == ["setup", "preload", "warm-up-killed", *after]
    assert schedule.total_budget_min(content) == 79 + 6
    assert "warm-up-killed" not in [p.name for p in schedule.timeline(7, "postgres")]


def test_clickhouse_only_loses_the_replica_no_server_reaches() -> None:
    """Every ClickHouse-only server reaches replica 1, as a self-hosted replicated cluster
    must, and F8a kills replica 2: no write is acknowledged by the replica it loses, no
    server moves, and each heal waits until both replicas caught up. Under the Postgres
    authority B reaches replica 2 and moves to replica 1 while it is down."""
    assert set(ClickHouseDeployment.REPLICA_OF.values()) == {1}
    f8 = _phase("clickhouse", "F8").steps
    (kill,) = [s for s in f8 if s.opens == "F8a"]
    assert kill.args == {"replica": 2}
    assert not {"switch_b_to_ch1", "switch_b_back"} & {s.name for s in f8}
    heals = [(s.name, s.closes, dict(s.args)) for s in f8 if s.closes]
    assert heals == [
        ("wait_caught_up", "F8a", {"fault": "F8a"}),
        ("wait_caught_up", "F8b", {"fault": "F8b"}),
    ]
    assert PostgresDeployment.REPLICA_OF == {"A": 1, "B": 2, "C": 1}
    assert "switch_b_to_ch1" in {s.name for s in _phase("postgres", "F8").steps}


def test_clickhouse_only_runs_the_faults_its_mode_has_and_the_leakage_file_after_f4() -> None:
    """No Postgres to fail over, no lanes to duplicate a delivery and no embedding stage to
    stall: F2 meets the write fence, F6 the KeeperMap lease, and with no router F4 needs no
    required registry, so the leakage file runs after it, once B and C stop."""
    names = [p.name for p in schedule.timeline(7, "clickhouse")]
    assert names[0] == "setup" and names[-1] == "teardown"
    assert {"F2", "F4", "F5", "F6", "F8"} <= set(names)
    assert not {"F1a", "F1b", "F3", "F7"} & set(names)
    assert names.index("F4") < names.index("quiesce 2") < names.index("leakage")
    assert names.index("leakage") < names.index("oracle 2")
    steps = [(s.name, dict(s.args)) for s in _phase("clickhouse", "leakage").steps]
    assert steps == [("restart_bc", {"workers": "off"}), ("leakage", {})]
    every = {s.name for _, s in _steps("clickhouse")}
    assert not every & {"registry_required", "kill_primary", "reconcile", "embedder_down"}
    assert "wait_caught_up" in {s.name for s in _phase("clickhouse", "F8").steps}
    f6 = [(s.name, dict(s.args)) for s in _phase("clickhouse", "F6").steps]
    assert f6[0] == ("delay_holder", {"store": "ch", "delay_s": 2.0 * schedule.LEASE_TTL_S})
    assert ("check_stale_term_writes", {}) not in f6
    assert not [s for s in _phase("clickhouse", "F5").steps if s.after]


def test_lite_kills_its_one_process_mid_write_and_restarts_it() -> None:
    names = [p.name for p in schedule.timeline(7, "lite")]
    assert names == ["setup", "preload", "F5", "quiesce", "oracle", "teardown"]
    steps = [s.name for s in _phase("lite", "F5").steps]
    assert steps.index("bulk_burst") < steps.index("kill_server")
    assert steps.index("erase_during") < steps.index("kill_server")
    (kill,) = [s for s in _phase("lite", "F5").steps if s.name == "kill_server"]
    (restart,) = [s for s in _phase("lite", "F5").steps if s.name == "restart_killed"]
    assert kill.opens == restart.closes == "F5.lite"
    # The kill waits for the erasures' saga rows, so it cuts a saga, not a request.
    assert kill.after == "sagas_registered"


def test_each_profile_names_its_storage_and_no_other_modes_settings() -> None:
    pg, ch, lite, content = (schedule.gate_env(p) for p in schedule.PROFILES)
    assert content == pg
    assert pg["LOOM_STORAGE_AUTHORITY"] == "postgres" and pg["LOOM_PG_DURABILITY"]
    assert ch["LOOM_STORAGE_AUTHORITY"] == "clickhouse"
    assert ch["LOOM_CH_REPLICATED_MERGETREE"] == "true"
    for env in (ch, lite):
        assert not [k for k in env if k.startswith(("LOOM_PG_", "LOOM_ROUTER_", "LOOM_SQL_"))]
    assert lite.get("LOOM_STORAGE_AUTHORITY", "clickhouse") == "clickhouse"
    assert "LOOM_CH_REPLICATED_MERGETREE" not in lite and "LOOM_DEPLOYMENT" not in lite
    for env in (pg, ch, lite):
        assert env["LOOM_AUTH_REQUIRED"] == "true"
        assert env["LOOM_EMBEDDING_PROVIDER"] == "compatible"


def test_each_during_fault_erasure_scope_is_its_own_and_written_before() -> None:
    values = [v for f in schedule.DURING for _, v in schedule.during_scopes(f).values()]
    assert len(values) == len(set(values))
    written: dict[str, set[str]] = {org: set() for org in schedule.ORGS}
    for org in schedule.ORGS:
        for op in itertools.islice(schedule.ops(3, org, "write"), 5000):
            written[org] |= {op.namespace, op.user_id, op.session_id}
    for fault in schedule.DURING:
        for org, value in schedule.during_scopes(fault).values():
            assert org != "fg-d" and value in written[org]


def test_a_memory_key_belongs_to_one_session_and_orgs_share_keys() -> None:
    """memory.delete tombstones a key under any session of its user when the caller's holds
    none, so a key written in two sessions would lose one session's row to the other's
    delete."""
    keys: dict[str, set[str]] = {}
    for org in schedule.ORGS:
        session_of: dict[str, str] = {}
        for op in itertools.islice(schedule.ops(3, org, "write"), 5000):
            if op.op.startswith("memory."):
                assert session_of.setdefault(op.key, op.session_id) == op.session_id
        keys[org] = set(session_of)
    assert keys["fg-a"] & keys["fg-b"] & keys["fg-c"] & keys["fg-d"]


def test_sessions_share_document_keys() -> None:
    """A document is stored under no session, so its key names none and every session
    revises the same documents."""
    keys = {
        op.key
        for op in itertools.islice(schedule.ops(3, "fg-a", "write"), 5000)
        if op.op == "knowledge.upsert"
    }
    assert keys == {f"k-{n}" for n in range(schedule.KEYS_PER_SCOPE)}


@pytest.fixture(params=["postgres", "clickhouse"])
def gate_settings(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's settings as the gate configures its servers, in each profile that
    deletes an org."""
    env = schedule.gate_env(request.param)
    if request.param == "postgres":
        env["LOOM_PG_DSN"] = "postgres://loom@127.0.0.1:1/loom"
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    fresh = Settings(_env_file=None)
    for name in type(settings).model_fields:
        if getattr(fresh, name) != getattr(settings, name):
            monkeypatch.setattr(settings, name, getattr(fresh, name))


@pytest.mark.usefixtures("gate_settings")
def test_the_worker_rule_holds_every_pass_deadline_at_900_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {n: registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names()}
    plan = schedule.worker_plan(registry, settings)
    for name, value in plan.settings.items():
        monkeypatch.setattr(settings, name, value)
    after = {n: registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names()}
    assert max(after.values()) <= schedule.MAX_DEADLINE_S, after
    long = {n for n, s in before.items() if s > schedule.MAX_DEADLINE_S}
    assert set(plan.lowered) | set(plan.off) == long
    assert {"instance_transfers", "erasure_reclaim"} <= long
    assert "instance_transfers" in plan.lowered and "erasure_reclaim" in plan.off
    # A lowered pass is a positive time: none is lowered below its budgets.
    assert all(value > 0 for value in plan.settings.values() if value is not False)


@pytest.mark.parametrize("profile", ["clickhouse", "lite"])
def test_the_servers_run_the_orphan_scan_the_search_check_waits_for(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in schedule.gate_env(profile).items():
        monkeypatch.setenv(name, value)
    served = Settings(_env_file=None)
    assert served.embedding_worker_enabled
    assert served.embedding_worker_idle_interval_seconds == schedule.ORPHAN_SCAN_S
    grace = served.orphan_vector_reconcile_grace_seconds
    assert grace == schedule.ORPHAN_GRACE_S < served.embedding_worker_orphan_recent_seconds


def test_setting_values_become_the_environment_a_server_reads() -> None:
    env = schedule.setting_env({"erasure_reclaim_enabled": False, "x_max_pass_s": 700})
    assert env == {"LOOM_ERASURE_RECLAIM_ENABLED": "false", "LOOM_X_MAX_PASS_S": "700"}


def test_a_worker_with_no_switch_past_the_deadline_refuses_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (row,) = [r for r in registry._WORKERS if r.name == "instance_transfers"]
    assert row.enabled is None
    monkeypatch.setattr(schedule, "_within", lambda info, value: False)
    with pytest.raises(schedule.SetupRefused, match="instance_transfers"):
        schedule.worker_plan(registry, settings)


def _timed(row: rungs.Rung) -> rungs.Rung:
    return replace(
        row,
        oracle_budget_min=rungs.Figure(30, "a timed run"),
        job_timeout_min=rungs.Figure(300, "a timed run"),
    )


@pytest.mark.parametrize("name", sorted(rungs.RUNGS))
def test_a_rung_offers_its_rows_load_over_its_orgs(name: str) -> None:
    row = rungs.rung(name, {name: _timed(rungs.RUNGS[name])})
    orgs = row.org_names("12345-1")
    assert len(set(orgs)) == len(orgs) == row.orgs.value == 500
    assert rungs.admin_org("12345-1") not in orgs
    assert all(oracle.sentinel_org(f"fg:{org}:1") == org for org in orgs)
    assert oracle.sentinel_org(f"fg:{rungs.admin_org('12345-1')}:1") == rungs.admin_org("12345-1")
    # A cell keeps an earlier run's orgs: the next run, or a re-run, names its own.
    assert row.org_names("12345-1") == orgs
    assert not set(orgs) & set(row.org_names("12345-2"))
    writes, reads = row.write_rates(), row.read_rates()
    assert writes.keys() == {op for op, _ in schedule.WRITE_OPS}
    assert reads.keys() == {op for op, _ in schedule.READ_OPS}
    assert sum(writes.values()) == pytest.approx(347)
    assert sum(v for op, v in reads.items() if op.endswith(".search")) == pytest.approx(694)
    assert sum(v for op, v in reads.items() if not op.endswith(".search")) == pytest.approx(694)
    assert row.quiesce_bound_s(0) == rungs.QUIESCE_FLOOR_S
    assert row.quiesce_bound_s(347 * 60) == pytest.approx(rungs.QUIESCE_FLOOR_S + 120)


def test_a_phase_short_of_the_rows_load_or_a_cell_short_of_its_documents_is_named() -> None:
    row = rungs.RUNGS["1e8"]
    rates = {**row.write_rates(), **row.read_rates()}
    full = {op: round(rate * 100) for op, rate in rates.items()}
    assert row.short_of_load(full, {}, 100.0) == ""
    halved = {**full, "memory.search": full["memory.search"] // 2}
    assert row.short_of_load(halved, {}, 100.0).endswith(
        "search requests a second of the row's 694"
    )
    lost = {"memory.set": sum(full.values()) // 50}
    assert (
        row.short_of_load(full, lost, 100.0)
        == f"{lost['memory.set']} of {sum(full.values())} requests unanswered"
    )
    assert row.short_of_documents(int(rungs.DOCUMENTS_FLOOR * row.documents.value)) == ""
    assert "short of rung 1e8's 100,000,000" in row.short_of_documents(1_000)


def test_a_rung_with_no_row_or_no_timed_budget_is_refused() -> None:
    with pytest.raises(rungs.RungRefused, match="no row"):
        rungs.rung("1e10")
    for name in rungs.RUNGS:
        with pytest.raises(rungs.RungRefused, match="oracle_budget_min or job_timeout_min"):
            rungs.rung(name)
    half = replace(rungs.RUNGS["1e8"], oracle_budget_min=rungs.Figure(30, "a timed run"))
    with pytest.raises(rungs.RungRefused, match="no job_timeout_min"):
        rungs.rung("1e8", {"1e8": half})


def test_the_hosted_timeline_fits_its_budgets_and_rebuilds_the_standby_first() -> None:
    phases = schedule.hosted(7, 30.0, 30)
    assert phases == schedule.hosted(7, 30.0, 30)
    assert schedule.total_budget_min(phases) == 127 + 2 * 30
    (f1b,) = [p for p in phases if p.name == "F1b"]
    names = [s.name for s in f1b.steps]
    order = ["stop_loom", "wait_two_terms", "read_replay_point", "wait_sync_standby", "reconcile"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    assert names[-1] == "start_loom"
    for phase in phases:
        times = [s.at_s for s in phase.steps if s.at_s]
        assert times == sorted(times), phase.name
    # Org deletion, compaction and the leakage file are the local rung's.
    steps = {s.name for p in phases for s in p.steps}
    assert not {"leakage", "suspend_and_delete_d", "restart_bc_reclaim"} & steps
