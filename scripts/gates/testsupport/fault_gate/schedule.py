"""The fault gate's fixed schedule: its phases in order with their budgets, the timed steps
of each fault with the heal that ends it, the seeded op sequence of the workload, and the
setup rule that holds every enabled worker's pass deadline at 900 s, so the org stop wait
of F4 (`org_delete.stop_bound_s`) ends within the run.

Four profiles, each a timeline of the faults its mode has: `postgres` (the Postgres
authority beside two ClickHouse replicas), `clickhouse` (ClickHouse-only on the same two
replicas), `lite` (Loom Lite, one process on embedded chDB) and `content` (the Postgres
authority with its content shards, whose timeline runs the registered content cases,
cases.py).

Pure: no I/O. The gate records the timeline and the seed in its artifact with the build.
"""

from __future__ import annotations

import random
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

PROFILES = ("postgres", "clickhouse", "lite", "content")
# The gate's cases: the faults, the invariants (I4 on content shards alone) and the
# two-store reconciliation.
CASES = (
    *("F1a", "F1b", "F2", "F3", "F4", "F5", "F6", "F7", "F8a", "F8b"),
    *("I1", "I2", "I3", "I4", "R"),
)

# Each profile's job timeout in .github/workflows/fault-gate.yml, past its budget.
JOB_TIMEOUT_MIN = {"postgres": 200, "clickhouse": 185, "lite": 80, "content": 105}
# A worker pass deadline the org stop wait can wait out within F4.
MAX_DEADLINE_S = 900.0
# The lease TTL's floor (catalog: supervisor_lease_ttl_s ge=24); two terms are 48 s.
LEASE_TTL_S = 24
# The lane slot TTL (server/memory/app/pg_lanes.py) that F3 stops its sender past, twice.
LANE_TTL_S = 10.0
# How long F3 waits for a publication insert to be held before the run fails.
HELD_S = 120.0
# Under ClickHouse alone `memory.set` answers a new key before its search document is
# stored, and a kill or an outage can lose the step that stores it. The embedding worker's
# orphan scan takes such a row once it is ORPHAN_GRACE_S old, longer than F2 holds an
# insert (60 s), on a pass at most ORPHAN_SCAN_S after the last (its idle interval).
ORPHAN_GRACE_S = 90
ORPHAN_SCAN_S = 30
# The oracle's checks in each profile: R compares Postgres with every replica, or under
# ClickHouse-only the two replicas with each other; Lite holds one copy.
CHECKS = {
    "postgres": ("I1", "I2", "I3", "R"),
    "clickhouse": ("I1", "I2", "I3", "R"),
    "lite": ("I1", "I2", "I3"),
    "content": ("I1", "I2", "I3", "I4", "R"),
}

ORGS = ("fg-a", "fg-b", "fg-c", "fg-d")
ADMIN_ORG = "fg-admin"
# Shared by every org, so a leak has something to find.
NAMESPACES = ("ns-1", "ns-2", "ns-3", "ns-4")
USERS = ("u-1", "u-2", "u-3", "u-4")
SESSIONS = ("s-1", "s-2", "s-3", "s-4")
KEYS_PER_SCOPE = 64

# The servers' signing root, which the workload mints its tokens under.
JWT_SECRET = "ci-only-fault-gate-jwt-secret-0123456789abcdef"

# Every server's settings in every profile, beside the store addresses (deployment.py): the
# tenant-isolation job's (ci.yml, `tenant-isolation`), with the gate's changes.
_COMMON_ENV: dict[str, str] = {
    "LOOM_ENV_FILE": "",
    "LOOM_SETTINGS_FILE": "",
    "LOOM_AUTH_REQUIRED": "true",
    "LOOM_JWT_SECRET": JWT_SECRET,
    "LOOM_SEALING_SECRET": "ci-only-fault-gate-sealing-root-0123456789abcdef",
    "LOOM_TRUSTED_CALLERS": "gateway",
    "LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS": "1",
    "LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS": "2",
    "LOOM_LLM_PROVIDER": "fake",
    "LOOM_LATENCY_BUDGET_MULTIPLIER": "10",
    "LOOM_ASSISTANT_ENABLED": "true",
    "LOOM_ASSISTANT_PROVIDER": "fake",
    "LOOM_CODE_ORG": "ci",
    "LOOM_CODE_NAMESPACE": "code-ci",
    "LOOM_CODE_REPO": "example/ci",
    # The stub embedder (embedder.py) answers fake-ngram-1024 vectors.
    "LOOM_EMBEDDING_PROVIDER": "compatible",
    "LOOM_EMBEDDING_MODEL": "fault-gate-stub",
    "LOOM_EMBEDDING_DIM": "1024",
    # The least the boot accepts beside the 30 s revocation cache and keyring refresh: S.
    "LOOM_JWT_REVOCATION_MAX_STALE_SECONDS": "90",
    "LOOM_SHUTDOWN_READY_DELAY_S": "0",
}
# A deployment of several processes on two replicas, which deletes orgs.
_REPLICATED_ENV: dict[str, str] = {
    "LOOM_DEPLOYMENT": "1",
    "LOOM_CH_REPLICATED_MERGETREE": "true",
    "LOOM_CH_CLUSTER": "default",
    "LOOM_SUPERVISOR_LEASE_TTL_S": str(LEASE_TTL_S),
    "LOOM_ORG_DELETE_GRACE_DAYS": "0",
    "LOOM_ORG_DELETE_INTERVAL_SECONDS": "600",
}
_POSTGRES_ENV: dict[str, str] = {
    **_REPLICATED_ENV,
    "LOOM_STORAGE_AUTHORITY": "postgres",
    "LOOM_PG_POOL_MAX_SIZE": "2",
    "LOOM_PG_DEDICATED_MAX_SESSIONS": "1",
    "LOOM_PG_DEDICATED_LONG_MAX_SESSIONS": "1",
    "LOOM_PG_ACQUIRE_WAIT_MS": "5000",
    "LOOM_PG_DURABILITY": "synchronous",
    "LOOM_SQL_SURFACE_PG_HOST": "primary:5432",
    "LOOM_PG_CONTENT_KEY_RETIRE_INTERVAL_S": "60",
    "LOOM_ROUTER_PLACEMENTS_PER_MINUTE": "600",
}
# The profiles in which a search document can follow its write's answer.
_CLICKHOUSE_ALONE_ENV: dict[str, str] = {
    "LOOM_ORPHAN_VECTOR_RECONCILE_GRACE_SECONDS": str(ORPHAN_GRACE_S),
    "LOOM_EMBEDDING_WORKER_IDLE_INTERVAL_SECONDS": str(ORPHAN_SCAN_S),
}
_PROFILE_ENV: dict[str, dict[str, str]] = {
    "postgres": _POSTGRES_ENV,
    "clickhouse": {
        **_REPLICATED_ENV,
        **_CLICKHOUSE_ALONE_ENV,
        "LOOM_STORAGE_AUTHORITY": "clickhouse",
    },
    # The shards are containers beside the Postgres profile's deployment (deployment.py).
    "content": _POSTGRES_ENV,
    # The Lite launcher sets LOOM_STORAGE=chdb; the one process runs the workers.
    "lite": _CLICKHOUSE_ALONE_ENV,
}


def gate_env(profile: str) -> dict[str, str]:
    """The settings every server of `profile` runs with."""
    return {**_COMMON_ENV, **_PROFILE_ENV[profile]}


@dataclass(frozen=True)
class Step:
    """One step of a phase, run in order at `at_s` seconds from the phase's start or later
    (0: as soon as the step before it ends). `opens` names the fault it starts, `closes` the
    fault it heals; `after` names an event the step waits for first."""

    name: str
    at_s: float = 0.0
    opens: str = ""
    closes: str = ""
    after: str = ""
    args: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Phase:
    name: str
    budget_min: float
    steps: tuple[Step, ...] = ()


def _erase(at_s: float, fault: str) -> Step:
    # Quiet user_id, namespace and session erasures sent while the fault holds (scopes of
    # their own, `during_scopes`), each with its own cut.
    return Step("erase_during", at_s, args={"fault": fault})


def timeline(seed: int, profile: str) -> tuple[Phase, ...]:
    """The run's phases in order for `profile`. Each timeline is fixed; `seed` picks which
    web worker of server A F5 kills."""
    return _TIMELINES[profile](random.Random(seed).randrange(2))


def _postgres(victim: int) -> tuple[Phase, ...]:
    return (
        Phase("setup", 20),
        Phase("preload", 8, (Step("preload"), Step("workload_start"))),
        Phase(
            "F1a",
            4,
            (
                _erase(10, "F1a"),
                Step("kill_primary", 15, opens="F1a"),
                Step("promote"),
                Step("switch_pg"),
                Step("rebuild_standby", closes="F1a"),
            ),
        ),
        Phase(
            "F1b",
            6,
            (
                Step("kill_primary", 15, opens="F1b"),
                Step("promote"),
                Step("switch_pg"),
                Step("stop_loom"),
                Step("wait_two_terms"),
                Step("read_replay_point"),
                Step("rebuild_standby"),
                Step("reconcile"),
                Step("start_loom", closes="F1b"),
            ),
        ),
        _f2(),
        Phase(
            "F3",
            3,
            (
                Step("hold_publication_response", 0, opens="F3"),
                Step("stop_sender", after="held"),
                _erase(1, "F3"),
                Step("cont_sender", closes="F3", args={"stopped_s": 2 * LANE_TTL_S}),
            ),
        ),
        _f5(victim, after="delivery_pass"),
        Phase(
            "F6",
            3,
            (
                Step(
                    "delay_holder",
                    0,
                    opens="F6",
                    args={"store": "pg", "delay_s": 2.0 * LEASE_TTL_S},
                ),
                Step("stop_holder", 2),
                Step("wait_new_term"),
                Step("pass_holder"),
                Step("cont_holder", closes="F6"),
                Step("check_stale_term_writes"),
            ),
        ),
        Phase(
            "F7",
            3,
            (
                Step("embedder_down", 0, opens="F7"),
                Step("embedder_slow", 60),
                Step("embedder_ok", 120, closes="F7"),
            ),
        ),
        Phase(
            "F8",
            5,
            (
                Step("kill_replica", 0, opens="F8a", args={"replica": 2}),
                Step("switch_b_to_ch1"),
                _erase(5, "F8a"),
                Step("start_replica", 60, args={"replica": 2}),
                Step("switch_b_back", after="replica_answers", closes="F8a"),
                Step("kill_both_replicas", 150, opens="F8b"),
                Step("start_both_replicas", 180, closes="F8b"),
            ),
        ),
        Phase("quiesce 1", 10, (Step("quiesce"),)),
        Phase("oracle 1", 9, (Step("oracle"),)),
        _leakage(),
        _f4(registry=True),
        Phase("quiesce 2", 10, (Step("quiesce"),)),
        Phase("oracle 2", 10, (Step("oracle"),)),
        Phase("teardown", 2),
    )


def _clickhouse(victim: int) -> tuple[Phase, ...]:
    """ClickHouse-only: no Postgres to fail over (F1), no lanes to duplicate a delivery (F3)
    and no vector stage to stall (F7). F2 meets the write fence and its KeeperMap keys, F6
    the KeeperMap lease, which has no fencing token, so F6 judges the invariants after the
    release in place of the stale-term check. With no router F4 needs no required registry,
    and the leakage file runs after it, once the writers stopped."""
    return (
        Phase("setup", 20),
        Phase("preload", 8, (Step("preload"), Step("workload_start"))),
        _f2(),
        _f5(victim, after=""),
        Phase(
            "F6",
            3,
            (
                Step(
                    "delay_holder",
                    0,
                    opens="F6",
                    args={"store": "ch", "delay_s": 2.0 * LEASE_TTL_S},
                ),
                Step("stop_holder", 2),
                Step("wait_new_term"),
                Step("pass_holder"),
                Step("cont_holder", closes="F6"),
            ),
        ),
        # Every server reaches replica 1, as a self-hosted replicated cluster must
        # (docs/architecture/clickhouse.md, "What sequential consistency covers"), so F8a
        # loses the other one. Each heal waits until both replicas caught up; R compares
        # them once the writers stop.
        Phase(
            "F8",
            6,
            (
                Step("kill_replica", 0, opens="F8a", args={"replica": 2}),
                _erase(5, "F8a"),
                Step("start_replica", 60, args={"replica": 2}),
                Step("wait_caught_up", closes="F8a", args={"fault": "F8a"}),
                Step("kill_both_replicas", 150, opens="F8b"),
                Step("start_both_replicas", 180),
                Step("wait_caught_up", closes="F8b", args={"fault": "F8b"}),
            ),
        ),
        Phase("quiesce 1", 10, (Step("quiesce"),)),
        Phase("oracle 1", 9, (Step("oracle"),)),
        _f4(registry=False),
        Phase("quiesce 2", 10, (Step("quiesce"),)),
        Phase(
            "leakage",
            16,
            (Step("restart_bc", args={"workers": "off"}), Step("leakage")),
        ),
        Phase("oracle 2", 10, (Step("oracle"),)),
        Phase("teardown", 2),
    )


def _content(_: int) -> tuple[Phase, ...]:
    """The registered content cases on the Postgres deployment with content shards, whose
    containers setup starts too, then the leakage file against the shards the cases left.
    The gate's own faults run in the postgres profile, and none reaches a shard."""
    # Here, not at the top: cases.py builds its phases from this module's Phase and Step.
    from scripts.gates.testsupport.fault_gate import cases as content_cases

    return (
        Phase("setup", 22),
        Phase("preload", 8, (Step("preload"), Step("workload_start"))),
        *(case.phase for case in content_cases.CASES.values()),
        Phase("quiesce", 10, (Step("quiesce"),)),
        Phase("oracle 1", 10, (Step("oracle"),)),
        _leakage(),
        Phase("oracle 2", 10, (Step("oracle"),)),
        Phase("teardown", 2),
    )


def _lite(_: int) -> tuple[Phase, ...]:
    """Loom Lite: one process, killed mid-write once the quiet erasures' sagas are
    registered, then started again on its directory. Its workers resume a saga the kill cut
    after the stale threshold, within the quiesce."""
    return (
        Phase("setup", 15),
        Phase(
            "preload",
            12,
            (
                Step("preload", args={"memories": 20_000, "chunks": 4_000, "turns": 400}),
                Step("workload_start"),
            ),
        ),
        Phase(
            "F5",
            6,
            (
                Step("bulk_burst", 0),
                _erase(2, "F5"),
                Step(
                    "kill_server",
                    5,
                    opens="F5.lite",
                    after="sagas_registered",
                    args={"name": "A"},
                ),
                Step("restart_killed", closes="F5.lite"),
            ),
        ),
        Phase("quiesce", 12, (Step("quiesce"),)),
        Phase("oracle", 10, (Step("oracle"),)),
        Phase("teardown", 3),
    )


def _f2() -> Phase:
    return Phase(
        "F2",
        5,
        (
            Step("ch_delay", 0, opens="F2.outage", args={"match": "INSERT", "delay_s": 60.0}),
            Step("ch_pass", 60),
            Step("wait_holds_released", 60, closes="F2.outage", args={"delay_s": 60.0}),
            Step("ch_delay", 125, opens="F2.late", args={"match": "INSERT", "delay_s": 8.0}),
            _erase(135, "F2"),
            Step("ch_pass", 185),
            Step("wait_holds_released", 185, closes="F2.late", args={"delay_s": 8.0}),
            Step("drop_guarded_insert", 200, opens="F2.drop"),
            Step("wait_dropped", closes="F2.drop"),
            Step("check_late_sends"),
        ),
    )


def _f5(victim: int, *, after: str) -> Phase:
    """A web worker of server A killed during a bulk_set burst, then the lease holder's
    process group (under the Postgres authority, during a delivery pass)."""
    return Phase(
        "F5",
        3,
        (
            Step("bulk_burst", 0),
            Step("kill_web_worker", 5, opens="F5.web", args={"worker": victim}),
            Step("restart_server_a", closes="F5.web"),
            Step("kill_holder", 60, opens="F5.holder", after=after),
            Step("restart_killed", closes="F5.holder"),
        ),
    )


def _f4(*, registry: bool) -> Phase:
    """Concurrent erasure, last. Under the Postgres authority the org registry is made
    required first; with no router the deployment's own directory serves the org ops."""
    first = (Step("registry_required"),) if registry else ()
    return Phase(
        "F4",
        55,
        (
            Step("workload_start"),
            *first,
            Step("wait_holder"),
            Step("suspend_and_delete_d"),
            Step("erase_f4", opens="F4.kill"),
            Step("cut_erasure_statement"),
            Step("kill_holder", 20),
            Step("restart_killed", closes="F4.kill"),
            Step("restart_bc_reclaim", after="org_d_left_wait"),
            Step("wait_f4_done"),
        ),
    )


def _leakage() -> Phase:
    """tests/integration/test_cross_principal_leakage.py whole, with no workers on B and C
    while it runs, as in the tenant-isolation job."""
    return Phase(
        "leakage",
        17,
        (
            Step("restart_bc", args={"workers": "off"}),
            Step("leakage"),
            Step("restart_bc", args={"workers": "auto"}),
        ),
    )


_TIMELINES = {
    "postgres": _postgres,
    "clickhouse": _clickhouse,
    "lite": _lite,
    "content": _content,
}


def hosted(seed: int, oracle_min: float, lease_ttl_s: int) -> tuple[Phase, ...]:
    """The timeline at a hosted rung (rungs.py), on a Postgres-authority cell whose Loom
    pods carry fault proxy sidecars (docs/operations/kubernetes.md, "Fault proxy"). F1
    goes through the provider's failover call, F5 and F4's kill delete a pod, F7 takes
    down the gate's own embedder, which the cell calls, and the others set the sidecars.
    A sidecar that delays every Postgres request stands in for SIGSTOP (F3, F6). The setup
    waits until the owed deliveries stop growing at the offered rate. Org deletion and
    compaction follow the cell's own intervals and deadlines, so the local rung checks
    them, and I3 is the gate's own cross-org check, since the leakage file needs the fake
    providers. Each quiesce holds the rung's own bound (rungs.Rung.quiesce_bound_s), so
    its phase has no budget of its own; `oracle_min` is the rung's timed oracle budget and
    `lease_ttl_s` the cell's workers-lease term. `seed` picks which web pod F5 deletes."""
    victim = random.Random(seed).randrange(2)
    stall_s = 2.0 * LANE_TTL_S
    return (
        Phase("setup", 15),
        Phase("preload", 10, (Step("preload"),)),
        Phase("steady", 12, (Step("workload_start"), Step("wait_steady"))),
        Phase(
            "F1a",
            10,
            (
                _erase(10, "F1a"),
                Step("failover", 15, opens="F1a"),
                Step("wait_resumed"),
                Step("wait_sync_standby", closes="F1a"),
            ),
        ),
        Phase(
            "F1b",
            20,
            (
                Step("failover", 15, opens="F1b"),
                Step("stop_loom"),
                Step("wait_two_terms"),
                Step("read_replay_point"),
                Step("wait_sync_standby"),
                Step("reconcile"),
                Step("start_loom", closes="F1b"),
            ),
        ),
        _f2(),
        # The budget outlasts every wait of F3 run to its bound: HELD_S for a held insert,
        # hosted.ACK_S for each of its four sidecar mode changes, the sender's stop, and the
        # delay a request held at the release still waits plus hosted.UPSTREAM_S. A step
        # past its bound already fails the run, so the budget adds no failure of its own.
        Phase(
            "F3",
            5,
            (
                Step("hold_publication_response", 0, opens="F3"),
                Step("delay_sender", after="held", args={"delay_s": stall_s}),
                _erase(1, "F3"),
                Step("release_sender", closes="F3", args={"stopped_s": stall_s}),
            ),
        ),
        Phase(
            "F5",
            8,
            (
                Step("bulk_burst", 0),
                Step("delete_web_pod", 5, opens="F5.web", args={"index": victim}),
                Step("wait_pods_ready", closes="F5.web"),
                Step("delete_holder_pod", 120, opens="F5.holder", after="delivery_pass"),
                Step("wait_pods_ready", closes="F5.holder"),
            ),
        ),
        Phase(
            "F6",
            4,
            (
                Step(
                    "delay_holder",
                    0,
                    opens="F6",
                    args={"store": "pg", "delay_s": 2.0 * lease_ttl_s},
                ),
                Step("wait_new_term"),
                Step("pass_holder"),
                Step("wait_released", closes="F6", args={"delay_s": 2.0 * lease_ttl_s}),
            ),
        ),
        Phase(
            "F7",
            3,
            (
                Step("embedder_down", 0, opens="F7"),
                Step("embedder_slow", 60),
                Step("embedder_ok", 120, closes="F7"),
            ),
        ),
        Phase(
            "F8",
            3,
            (
                Step("cut_clickhouse", 0, opens="F8"),
                _erase(5, "F8a"),
                Step("ch_pass", 30, closes="F8"),
            ),
        ),
        Phase("quiesce 1", 0, (Step("quiesce"),)),
        Phase("oracle 1", oracle_min, (Step("oracle"),)),
        Phase(
            "F4",
            30,
            (
                Step("workload_start"),
                Step("erase_f4", opens="F4.kill"),
                Step("cut_erasure_statement"),
                Step("delete_eraser_pod", 20),
                Step("wait_pods_ready", closes="F4.kill"),
                Step("wait_f4_done"),
            ),
        ),
        Phase("quiesce 2", 0, (Step("quiesce"),)),
        Phase("oracle 2", oracle_min, (Step("oracle"),)),
        Phase("teardown", 2),
    )


def total_budget_min(phases: tuple[Phase, ...]) -> float:
    return sum(p.budget_min for p in phases)


def cases(profile: str) -> frozenset[str]:
    """The cases a run of `profile` covers: the faults its timeline opens and its oracle's
    checks."""
    faults = {s.opens.split(".")[0] for p in timeline(0, profile) for s in p.steps if s.opens}
    return frozenset(faults) | frozenset(CHECKS[profile])


def erased_during(profile: str) -> tuple[str, ...]:
    """The faults during which a run of `profile` sends its quiet erasures."""
    return tuple(
        s.args["fault"] for p in timeline(0, profile) for s in p.steps if s.name == "erase_during"
    )


# The erasures sent while a fault holds: one quiet user_id, namespace and session scope a
# fault, each of its own, in orgs A to C (org D is deleted in F4). Lite's F5 sends its own;
# the other profiles write into its scopes and never erase them.
DURING = ("F1a", "F2", "F3", "F8a", "F5")


def during_scopes(fault: str) -> dict[str, tuple[str, str]]:
    """Scope type -> (org, value) of the erasures sent during `fault`."""
    org = ORGS[DURING.index(fault) % 3]
    tag = fault.lower()
    return {
        "user_id": (org, f"q-{tag}-u"),
        "namespace": (org, f"q-{tag}-n"),
        "session": (org, f"q-{tag}-s"),
    }


# F4's erasures: user_id and namespace contended and quiet; namespace_list, session and
# speaker quiet; in orgs A, B and C.
F4_SCOPES: tuple[tuple[str, str, str, bool], ...] = (
    ("user_id", "fg-a", "u-1", True),
    ("namespace", "fg-a", "ns-1", True),
    ("user_id", "fg-b", "u-2", False),
    ("namespace", "fg-b", "ns-2", False),
    ("namespace_list", "fg-c", '["ns-3", "ns-4"]', False),
    ("session", "fg-c", "s-1", False),
    ("speaker", "fg-b", "meeting", False),
)


@dataclass(frozen=True)
class Op:
    op: str
    org: str
    namespace: str
    user_id: str
    session_id: str
    key: str


# Writes and reads by share, about 20 a second each over the four orgs.
WRITE_OPS = (
    ("memory.set", 40),
    ("memory.update_by_id", 15),
    ("memory.delete", 5),
    ("memory.bulk_set", 10),
    ("knowledge.upsert", 15),
    ("conversation.append", 15),
)
READ_OPS = (
    ("memory.get", 35),
    ("memory.search", 30),
    ("knowledge.search", 20),
    ("memory.history", 15),
)


def ops(
    seed: int,
    org: str,
    kind: str,
    rates: Mapping[str, float] | None = None,
    stands_for: str = "",
) -> Iterator[Op]:
    """The seeded sequence of `kind` ("write" or "read") ops for `org`, without end, drawn
    by the local rung's shares or by `rates` (op -> requests a second, a hosted rung's).
    `org` writes into the during-fault scopes of `stands_for`, the org of ORGS it stands
    for at a hosted rung (itself by default)."""
    rng = random.Random(f"{seed}:{org}:{kind}")
    table = tuple((rates or dict(WRITE_OPS if kind == "write" else READ_OPS)).items())
    names = [name for name, _ in table]
    weights = [weight for _, weight in table]
    scoped = stands_for or org
    written = namespaces(scoped)
    users = USERS + _extra(scoped, "user_id")
    sessions = SESSIONS + _extra(scoped, "session")
    while True:
        namespace = rng.choice(written)
        user = rng.choice(users)
        session = rng.choice(sessions)
        key = f"k-{rng.randrange(KEYS_PER_SCOPE)}"
        name = rng.choices(names, weights)[0]
        # Each session writes memory keys of its own: memory.delete tombstones a key under
        # any session of its user when the caller's holds none, and the oracle judges a key
        # per session. A document is stored under no session, so its key stays shared and
        # its revisions come from every session.
        if name.startswith("memory."):
            key = f"{session}:{key}"
        yield Op(name, org, namespace, user, session, key)


def namespaces(org: str) -> tuple[str, ...]:
    """The namespaces `org`'s writers write into."""
    return NAMESPACES + _extra(org, "namespace")


def _extra(org: str, scope_type: str) -> tuple[str, ...]:
    """The during-fault erasure scopes of `scope_type` that `org` writes into until each is
    erased."""
    scopes = (during_scopes(fault)[scope_type] for fault in DURING)
    return tuple(value for o, value in scopes if o == org)


@dataclass
class WorkerPlan:
    # Setting name -> the value the gate gives every server.
    settings: dict[str, Any] = field(default_factory=dict)
    lowered: list[str] = field(default_factory=list)
    off: list[str] = field(default_factory=list)


def setting_env(values: Mapping[str, Any]) -> dict[str, str]:
    """Setting values as the environment a server reads them from."""
    return {
        f"LOOM_{name.upper()}": ("true" if v else "false") if isinstance(v, bool) else str(v)
        for name, v in values.items()
    }


class SetupRefused(RuntimeError):
    """Setup cannot hold a worker's pass deadline at MAX_DEADLINE_S."""


def worker_plan(registry: Any, settings: Any) -> WorkerPlan:
    """The setting changes that hold every enabled worker's pass deadline at MAX_DEADLINE_S,
    read from `registry` (server.workers.registry) under `settings` as configured: a worker
    past it gets its max-pass setting lowered to MAX_DEADLINE_S less its headroom and fetch
    budgets where that is within the setting's bounds, and is turned off otherwise. One
    with neither refuses setup by name."""
    plan = WorkerPlan()
    fields = type(settings).model_fields
    for row in registry._WORKERS:
        if not registry._is_enabled(row):
            continue
        spec = registry.worker_spec(row.name)
        if spec.deadline_seconds() <= MAX_DEADLINE_S:
            continue
        setting = row.max_pass_setting
        if setting and row.max_pass_attr is None and row.max_pass_live is None:
            fetch_s = spec.git_fetch_budgets * float(settings.code_git_fetch_timeout_s)
            value = MAX_DEADLINE_S - row.max_pass_headroom - fetch_s
            current = getattr(settings, setting)
            value = int(value) if isinstance(current, int) else value
            # Past the headroom and fetch budgets nothing is left to lower it to.
            if value > 0 and _within(fields[setting], value):
                plan.settings[setting] = value
                plan.lowered.append(row.name)
                continue
        if row.enabled is None:
            raise SetupRefused(
                f"worker {row.name}: its pass deadline {spec.deadline_seconds():.0f} s is past "
                f"{MAX_DEADLINE_S:.0f} s and it has no switch"
            )
        plan.settings[row.enabled] = False
        plan.off.append(row.name)
    return plan


def _within(info: Any, value: float) -> bool:
    """Whether `value` meets the bounds a settings field declares."""
    for bound in info.metadata:
        ge, gt, le, lt = (getattr(bound, name, None) for name in ("ge", "gt", "le", "lt"))
        if (ge is not None and value < ge) or (gt is not None and value <= gt):
            return False
        if (le is not None and value > le) or (lt is not None and value >= lt):
            return False
    return True
