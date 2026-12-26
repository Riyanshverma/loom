"""The deployments the fault gate drives, built from this checkout, one per profile:

postgres    Postgres with one synchronous standby (dev/ci_start_postgres.sh), two ClickHouse
            replicas of one shard with three Keeper nodes
            (dev/docker-compose.ch-replicas-2.yml), a router whose only cell the deployment
            is, and three Loom servers: A serves with no workers, B and C contend for the
            workers lease. A FaultProxy sits between each process and each store.
clickhouse  ClickHouse-only on the same two replicas: the three servers, each with its
            ClickHouse proxy, and no Postgres or router.
lite        Loom Lite: one process on embedded chDB that runs the workers
            (tests/integration/_lite_server.py). The gate reads its engine through the
            harness's ClickHouse HTTP endpoint, as the integration suite does on Lite.
content     The postgres deployment with its content shards: two pooled shards and a
            dedicated one, each a single-replica ClickHouse container of its own, the first
            apart from the cell's replicated ClickHouse as a self-managed cell keeps it. A
            shard keeps its data on a local object store behind a filesystem cache
            (dev/clickhouse-shard/), the layout ClickHouse Cloud uses, so the oracle reads
            each search's reads from the object store (cold_reads.py, I4).

Each has the stub embedder, the reference extractor and the test end-user issuer. Every
container, network and process carries the run id and is removed by exact name when the run
ends, also after a failure. Under the Postgres authority servers A and C reach ch-1 and B
reaches ch-2, so rows one server writes through one replica are read through the other.
ClickHouse-only sends every server to ch-1, as a self-hosted replicated cluster must
(docs/architecture/clickhouse.md, "What sequential consistency covers").
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import httpx

from scripts.gates.testsupport.fault_gate import cold_reads, schedule
from scripts.gates.testsupport.fault_gate.embedder import StubEmbedder
from server.cli.cell import new_credential
from server.core.election_fence import ELECTION
from tests.integration._fault_proxy import FaultProxy
from tests.integration._replicated_database import BOOT_S, CREATE_DATABASE

T = TypeVar("T")
ROOT = Path(__file__).resolve().parents[4]
COMPOSE = ROOT / "dev" / "docker-compose.ch-replicas-2.yml"
# The compose file's fixed host ports, ch-1's then ch-2's.
CH_PORTS = (28123, 28124)
CH_USER = PG_USER = "loom"
CH_PASSWORD = PG_PASSWORD = "loomdev"
CELL = "fg"
# An ubuntu-latest runner has 16 GB: the run fails past this, sampled throughout.
PEAK_GB = 12.0
# Each table of `loom` on a replica: whether it is not yet serving or has entries left to
# fetch or mutate (merges change no row), the next entry of the table's log it copies to its
# queue, and the log's newest entry (`behind`).
_LOGS = (
    "SELECT table, is_readonly OR inserts_in_queue + part_mutations_in_queue > 0,"
    " log_pointer, log_max_index FROM system.replicas WHERE database = 'loom'"
)
# The tables whose rows for an org are work the Postgres authority still owes ClickHouse
# once the writers stop.
_OWED = (
    "loom.memory_deliveries",
    "loom.knowledge_deliveries",
    "loom.content_deliveries",
    "loom.mirror_deliveries",
    "loom.summary_deliveries",
    "loom.memory_unconfirmed",
    "loom.memory_vector_stage",
)


class GateError(RuntimeError):
    """Setup or a step could not do what the schedule says: the run fails, apart from the
    oracle's violations."""


def behind(logs: Mapping[int, Sequence[tuple[Any, ...]]], replica: int) -> int:
    """The tables `replica` has not caught up on, from each replica's `_LOGS` rows: not
    serving, entries left to fetch or mutate, or log entries not yet copied. A log numbers
    its entries from 0, so log_max_index 0 is an empty log, or one entry once another
    replica's pointer passed 0."""
    passed: dict[str, int] = defaultdict(int)
    for other, rows in logs.items():
        if other != replica:
            for table, _, pointer, _ in rows:
                passed[table] = max(passed[table], pointer)
    return sum(
        1
        for table, busy, pointer, newest in logs[replica]
        if busy or ((newest > 0 or passed[table] > 0) and pointer <= newest)
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def answers(port: int, path: str = "/ping") -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", timeout=2.0).is_success
    except httpx.HTTPError:
        return False


def wait_for(check: Callable[[], bool], timeout: float, what: str, every: float = 1.0) -> float:
    """Seconds until `check` held; GateError past `timeout`."""
    start = time.monotonic()
    while not check():
        if time.monotonic() - start > timeout:
            raise GateError(f"{what}: not within {timeout:.0f} s")
        time.sleep(every)
    return time.monotonic() - start


class Proc:
    """A child in a process group of its own, so a signal reaches the server and its workers
    child together."""

    def __init__(
        self, name: str, argv: list[str], env: dict[str, str], logs: Path, cwd: Path = ROOT
    ) -> None:
        self.name = name
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.log = logs / f"{name}.log"
        self.popen: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        with self.log.open("ab") as out:
            self.popen = subprocess.Popen(
                self.argv,
                env=self.env,
                cwd=self.cwd,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    @property
    def pgid(self) -> int:
        assert self.popen is not None
        return self.popen.pid

    def alive(self) -> bool:
        return self.popen is not None and self.popen.poll() is None

    def signal(self, sig: int) -> None:
        if self.popen is not None:
            try:
                os.killpg(self.pgid, sig)
            except ProcessLookupError:
                pass

    def stop(self, grace: float = 15.0) -> None:
        if self.popen is None:
            return
        self.signal(signal.SIGCONT)
        self.signal(signal.SIGTERM)
        try:
            self.popen.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        self.signal(signal.SIGKILL)  # the group: a workers child left behind too
        try:
            self.popen.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass

    def members(self) -> list[int]:
        """The pids of the group: the server, its web workers and its workers child."""
        pids = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if os.getpgid(int(entry.name)) == self.pgid:
                        pids.append(int(entry.name))
                except ProcessLookupError:
                    continue
        return pids


class ProxyHost:
    """The proxies' own event loop, in a thread, so the workload's loop never slows the
    relay of every store statement."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self.proxies: dict[str, FaultProxy] = {}

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=60)

    def add(self, name: str, host: str, port: int, *, tap: bool = False) -> FaultProxy:
        async def make() -> FaultProxy:
            proxy = FaultProxy(host, port, tap=tap)
            await proxy.start()
            return proxy

        self.proxies[name] = self.run(make())
        return self.proxies[name]

    def set(self, proxy: FaultProxy, mode: str, **attrs: Any) -> None:
        """Set a proxy's mode and its parameters in its own loop; `held` cleared."""

        async def apply() -> None:
            for key, value in attrs.items():
                setattr(proxy, key, value)
            if mode != "pass":
                proxy.held.clear()
            proxy.mode = mode

        self.run(apply())

    def switch(self, proxy: FaultProxy, host: str, port: int) -> None:
        self.run(proxy.switch(host, port))

    def close(self) -> None:
        for proxy in self.proxies.values():
            try:
                self.run(proxy.stop())
            except Exception:  # noqa: BLE001 — teardown goes on past a dead proxy
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)


@dataclass
class Server:
    """A Loom server: its port, web workers, workers mode and its two proxies."""

    name: str
    web_workers: int
    workers: str
    ch_replica: int
    port: int = field(default_factory=free_port)
    probe_port: int = field(default_factory=free_port)
    proc: Proc | None = None
    pg: FaultProxy | None = None
    ch: FaultProxy | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Deployment:
    """What every profile's deployment has: its Loom servers, the proxies' loop, the stub
    embedder, the reference extractor, the test end-user issuer and the memory sample."""

    profile = ""
    # Postgres beside ClickHouse: the oracle reconciles the two (oracle.reconcile).
    two_stores = False
    # A local deployment shares the runner, whose memory the run samples.
    samples_host = True

    def __init__(self, run_id: str, out: Path) -> None:
        self.run_id = run_id
        self.out = out
        self.logs = out / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.proxies = ProxyHost()
        self.embedder = self.stub_embedder()
        self.servers: dict[str, Server] = {}
        self.extras: list[Proc] = []
        self.plan_env: dict[str, str] = {}
        self.issuer_env: dict[str, str] = {}
        self.extractor_env: dict[str, str] = {}
        # The worker plan and D (child.py `facts`); a profile that deletes no org has none.
        self.facts: dict[str, Any] = {
            "settings": {},
            "lowered": [],
            "off": [],
            "d_s": 0.0,
            "window_s": 0.0,
        }
        self.peak_gb = 0.0
        self._sampling = self.samples_host
        if self.samples_host:
            threading.Thread(target=self._sample_memory, daemon=True).start()

    def stub_embedder(self) -> StubEmbedder:
        return StubEmbedder()

    # -- environment ----------------------------------------------------------------------

    @property
    def ch_ports(self) -> tuple[int, ...]:
        """The ports the gate reads each ClickHouse replica at, straight, in order."""
        raise NotImplementedError

    def base_env(self) -> dict[str, str]:
        env = {**os.environ, **schedule.gate_env(self.profile), **self.plan_env}
        env.update(self.issuer_env)
        env.update(self.extractor_env)
        env.update(
            {
                # scripts/serve.sh runs `python`: the gate's own, with Loom installed.
                "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]),
                "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk" / "python")]),
                "LOOM_EMBEDDING_BASE_URL": self.embedder.base_url,
                "LOOM_CH_USER": CH_USER,
                "LOOM_CH_PASSWORD": CH_PASSWORD,
                "LOOM_CH_DATABASE": "loom",
                "LOOM_CH_TELEMETRY_DATABASE": "loom_telemetry",
                "LOOM_CH_SECURE": "false",
            }
        )
        return env

    def cli_env(self, **extra: str) -> dict[str, str]:
        """A command run as the deployment's CLI, straight to the stores."""
        raise NotImplementedError

    def server_env(self, s: Server) -> dict[str, str]:
        raise NotImplementedError

    # -- commands ---------------------------------------------------------------------------

    def run(
        self, argv: list[str], *, env: dict[str, str] | None = None, timeout: float = 300
    ) -> subprocess.CompletedProcess[str]:
        """A command to its end; GateError naming it on a failure (its output in the log)."""
        name = re.sub(r"[^a-z0-9]+", "-", " ".join(argv[:4]).lower()).strip("-")[:60]
        result = subprocess.run(
            argv,
            env=env or {**os.environ},
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        with (self.logs / "commands.log").open("a") as log:
            log.write(f"$ {' '.join(argv[:6])} -> {result.returncode}\n{result.stdout[-4000:]}")
            log.write(result.stderr[-4000:] + "\n")
        if result.returncode:
            raise GateError(f"{name} exited {result.returncode}: {result.stderr[-600:]}")
        return result

    def loom(self, *args: str, env: dict[str, str] | None = None, timeout: float = 300) -> str:
        return self.run(
            [sys.executable, "-m", "server.cli", *args], env=env or self.cli_env(), timeout=timeout
        ).stdout

    def child(self, command: str, payload: dict[str, Any], timeout: float = 1800) -> Any:
        """The gate's own work run inside the deployment's configuration (child.py); its
        JSON."""
        src, dst = self.out / f"{command}.in.json", self.out / f"{command}.out.json"
        src.write_text(json.dumps({"two_stores": self.two_stores, **payload}))
        self.run(
            [sys.executable, "-m", "scripts.gates.testsupport.fault_gate.child", command]
            + [str(src), str(dst)],
            env=self.cli_env(),
            timeout=timeout,
        )
        return json.loads(dst.read_text())

    # -- setup ------------------------------------------------------------------------------

    def setup(self) -> dict[str, float]:
        raise NotImplementedError

    def _start_helpers(self) -> None:
        """The stub embedder, the reference extractor and the end-user issuer."""
        self.embedder.start()
        self._start_extractor()
        self.issuer_env = self._end_user_issuer()

    def _plan_workers(self) -> None:
        """Every enabled worker's pass deadline held at 900 s, so the org stop wait ends."""
        self.facts = self.child("facts", {})
        self.plan_env = schedule.setting_env(self.facts["settings"])
        if self.facts["d_s"] > schedule.MAX_DEADLINE_S:
            raise GateError(f"the org stop wait's D is {self.facts['d_s']:.0f} s past 900 s")

    def _start_extractor(self) -> None:
        token, port = secrets.token_hex(24), free_port()
        env = {**os.environ, "LOOM_EXTRACTOR_TOKEN": token, "LOOM_EXTRACTOR_PORT": str(port)}
        argv = [sys.executable, "-m", "loom_extractor"]
        proc = Proc("extractor", argv, env, self.logs, cwd=ROOT / "extractor")
        proc.start()
        self.extras.append(proc)
        wait_for(lambda: answers(port, "/healthz"), 60, "the reference extractor")
        self.extractor_env = {
            "LOOM_DOCUMENT_EXTRACTOR_URL": f"http://127.0.0.1:{port}",
            "LOOM_DOCUMENT_EXTRACTOR_TOKEN": token,
        }

    def _end_user_issuer(self) -> dict[str, str]:
        out = self.run([sys.executable, "-m", "tests.end_user_issuer", str(self.out)]).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    # -- processes --------------------------------------------------------------------------

    def start_server(self, name: str, *, workers: str | None = None) -> None:
        s = self.servers[name]
        if workers is not None:
            s.workers = workers
        self._launch(s, self.server_env(s))

    def _launch(self, s: Server, env: dict[str, str]) -> None:
        s.proc = Proc(f"server-{s.name}", ["sh", "scripts/serve.sh"], env, self.logs)
        s.proc.start()
        wait_for(lambda: self._healthy(s), BOOT_S, f"server {s.name}", 0.5)

    def _healthy(self, s: Server) -> bool:
        if s.proc is not None and not s.proc.alive():
            raise GateError(f"server {s.name} exited; see logs/{s.proc.log.name}")
        return answers(s.port, "/v1/health")

    def stop_server(self, name: str) -> None:
        s = self.servers[name]
        if s.proc is not None:
            s.proc.stop()
            s.proc = None

    def restart_server(self, name: str, *, workers: str | None = None) -> None:
        self.stop_server(name)
        self.start_server(name, workers=workers)

    def kill_server(self, name: str) -> None:
        s = self.servers[name]
        if s.proc is not None:
            s.proc.signal(signal.SIGKILL)
            assert s.proc.popen is not None
            s.proc.popen.wait(timeout=30)

    def _server_of(self, holder: str) -> str:
        """The server whose process group holds `holder`'s pid ("" for none)."""
        if not holder:
            return ""
        pid = int(holder.split(":")[1])
        for s in self.servers.values():
            if s.proc is not None and s.proc.alive() and pid in s.proc.members():
                return s.name
        return ""

    # -- what the steps read ----------------------------------------------------------------

    def holder(self) -> str:
        """The server holding the workers lease now ("" for none)."""
        return ""

    def lease_term(self) -> str:
        """The workers lease's current term, which a takeover changes ("" for none)."""
        return ""

    def org_deletion_step(self, org: str) -> str:
        """The step of `org`'s deletion record ("" for no record)."""
        return ""

    def deletion_record(self, org: str) -> str:
        """`org`'s deletion record's D and stop_from, for the report."""
        return ""

    def owed(self, orgs: tuple[str, ...]) -> int:
        """What the stores still owe each other for `orgs` once the writers stopped."""
        return 0

    def retirements_owed(self) -> int:
        """Orgs owed a content-key retirement (the Postgres authority's alone)."""
        return 0

    def start_mirror_sender(self) -> Proc | None:
        """The security mirrors' sender, for a run in which no server runs workers (the
        Postgres authority's alone)."""
        return None

    def search_reads(self) -> tuple[list[cold_reads.Statement], list[cold_reads.SourceRead]]:
        """The content shards' search statements since the last call, with their reads from
        the object store (I4); none without shards."""
        return [], []

    def plant_cold_read(self) -> str:
        """The self-check's I4 plant on a content shard: the query id of a search statement
        that read a scanned table from the object store; '' without shards."""
        return ""

    # -- memory -----------------------------------------------------------------------------

    def _sample_memory(self) -> None:
        while self._sampling:
            self.peak_gb = max(self.peak_gb, _used_gb())
            time.sleep(5)

    # -- teardown ---------------------------------------------------------------------------

    def teardown(self) -> None:
        """Every process the run started, by exact name; each step goes on past a failure."""
        self._sampling = False
        for s in self.servers.values():
            _quietly(functools.partial(self.stop_server, s.name))
        for proc in self.extras:
            _quietly(proc.stop)
        _quietly(self.embedder.stop)
        _quietly(self.proxies.close)


class ReplicatedDeployment(Deployment):
    """Two ClickHouse replicas of one shard with three Keeper nodes and servers A, B and C,
    each reaching its replica (REPLICA_OF) through a ClickHouse proxy of its own. A profile
    on it answers its own store reads."""

    # Server -> the replica it reaches.
    REPLICA_OF: dict[str, int]

    def __init__(self, run_id: str, out: Path) -> None:
        super().__init__(run_id, out)
        self.ch_project = f"loom-fault-{run_id}-ch"
        self.servers = {
            "A": Server("A", 2, "off", self.REPLICA_OF["A"]),
            "B": Server("B", 1, "auto", self.REPLICA_OF["B"]),
            "C": Server("C", 1, "auto", self.REPLICA_OF["C"]),
        }

    @property
    def ch_ports(self) -> tuple[int, ...]:
        return CH_PORTS

    def cli_env(self, **extra: str) -> dict[str, str]:
        return {
            **self.base_env(),
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(CH_PORTS[0]),
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:cli",
            **extra,
        }

    def server_env(self, s: Server) -> dict[str, str]:
        assert s.ch is not None
        return {
            **self.base_env(),
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(s.ch.port),
            "LOOM_BACKGROUND_WORKERS": s.workers,
            "LOOM_WEB_WORKERS": str(s.web_workers),
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:{s.name}",
            "PORT": str(s.port),
        }

    # -- ClickHouse -------------------------------------------------------------------------

    def compose(self, *args: str, timeout: float = 300) -> None:
        self.run(
            ["docker", "compose", "-p", self.ch_project, "-f", str(COMPOSE), *args],
            timeout=timeout,
        )

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host="127.0.0.1",
            port=CH_PORTS[replica - 1],
            username=CH_USER,
            password=CH_PASSWORD,
            database="default",
        )
        try:
            return [tuple(r) for r in client.query(sql, parameters=params).result_rows]
        finally:
            client.close()

    def ch_command(self, replica: int, sql: str) -> None:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host="127.0.0.1", port=CH_PORTS[replica - 1], username=CH_USER, password=CH_PASSWORD
        )
        try:
            client.command(sql)
        finally:
            client.close()

    def start_clickhouse(self) -> None:
        for port in CH_PORTS:
            if answers(port):
                raise GateError(f"port {port} already answers: another replica stack runs")
        self.compose("up", "-d", "--wait", timeout=600)
        for replica in (1, 2):
            for db in ("loom", "loom_telemetry"):
                self.ch_command(replica, CREATE_DATABASE.format(db=db))

    def kill_replica(self, replica: int) -> None:
        self.compose("kill", f"ch-{replica}")

    def start_replica(self, replica: int) -> None:
        self.compose("start", f"ch-{replica}")

    def caught_up(self, replica: int) -> bool:
        """Whether `replica` serves and holds every entry of its tables' logs (`behind`).
        The other replica's pointers only tell whether a log's entry 0 exists: one not
        answering counts as at 0, since its own wait judges it."""
        try:
            logs = {replica: self.ch_query(replica, _LOGS)}
        except Exception:  # noqa: BLE001 — a replica not answering yet has not caught up
            return False
        other = 3 - replica
        try:
            logs[other] = self.ch_query(other, _LOGS)
        except Exception:  # noqa: BLE001 — its pointers are context; its own wait judges it
            pass
        return behind(logs, replica) == 0

    def leakage_env(self) -> dict[str, str]:
        """The leakage file's environment: server A's, with its stores reached straight."""
        a = self.servers["A"]
        return {**self.server_env(a), "LOOM_BASE_URL": a.url, "LOOM_CH_PORT": str(CH_PORTS[0])}

    # -- setup ------------------------------------------------------------------------------

    def _add_ch_proxies(self) -> None:
        for s in self.servers.values():
            s.ch = self.proxies.add(f"{s.name}:ch", "127.0.0.1", CH_PORTS[s.ch_replica - 1])

    def teardown(self) -> None:
        super().teardown()
        _quietly(
            lambda: subprocess.run(
                ["docker", "compose", "-p", self.ch_project, "-f", str(COMPOSE), "down", "-v"],
                capture_output=True,
                timeout=300,
            )
        )


class ClickHouseDeployment(ReplicatedDeployment):
    """ClickHouse-only: every server reaches replica 1, which the store reads ask."""

    profile = "clickhouse"
    REPLICA_OF = {"A": 1, "B": 1, "C": 1}

    # -- what the steps read ----------------------------------------------------------------

    def holder(self) -> str:
        rows = self.ch_query(
            1,
            "SELECT holder FROM loom._migration_lock WHERE name = {name:String}"
            " AND renewed_at + toIntervalSecond(ttl_s) >= now64(3)",
            name=ELECTION,
        )
        return self._server_of(str(rows[0][0]) if rows else "")

    def lease_term(self) -> str:
        # A KeeperMap key has no token: a takeover writes another holder.
        rows = self.ch_query(
            1, "SELECT holder FROM loom._migration_lock WHERE name = {name:String}", name=ELECTION
        )
        return str(rows[0][0]) if rows else ""

    def org_deletion_step(self, org: str) -> str:
        rows = self.ch_query(
            1, "SELECT step FROM loom.org_deletions FINAL WHERE org = {org:String}", org=org
        )
        return str(rows[0][0]) if rows else ""

    def deletion_record(self, org: str) -> str:
        rows = self.ch_query(
            1,
            "SELECT d_s, stop_from FROM loom.org_deletions FINAL WHERE org = {org:String}",
            org=org,
        )
        return "|".join(str(v) for v in rows[0]) if rows else ""

    def owed(self, orgs: tuple[str, ...]) -> int:
        """With one store nothing is owed between stores: the replicas' backlog, so every
        replica shows each row."""
        logs = {replica: self.ch_query(replica, _LOGS) for replica in (1, 2)}
        return sum(behind(logs, replica) for replica in (1, 2))

    # -- setup ------------------------------------------------------------------------------

    def setup(self) -> dict[str, float]:
        times: dict[str, float] = {}
        start = time.monotonic()
        self.start_clickhouse()
        times["stores"] = time.monotonic() - start
        self._start_helpers()
        self._add_ch_proxies()
        self._plan_workers()
        boot = time.monotonic()
        self.loom("migrate", timeout=BOOT_S)
        times["migrate"] = time.monotonic() - boot
        for name in self.servers:
            self.start_server(name)
        times["setup"] = time.monotonic() - start
        return times


class PostgresDeployment(ReplicatedDeployment):
    """The Postgres authority on the same two replicas: Postgres with a synchronous standby,
    a router whose only cell the deployment is, and a Postgres proxy for each process."""

    profile = "postgres"
    two_stores = True
    REPLICA_OF = {"A": 1, "B": 2, "C": 1}

    def __init__(self, run_id: str, out: Path) -> None:
        super().__init__(run_id, out)
        self.pg_name = f"loom-fault-{run_id}-pg"
        self.pg_net = f"{self.pg_name}-net"
        self.sql_net = f"loom-fault-{run_id}-sql"
        self.pg_port = free_port()
        # The current primary and synchronous standby containers.
        self.primary = self.pg_name
        self.standby = f"{self.pg_name}-standby"
        # Every container teardown removes: each Postgres node, and a profile's own.
        self.containers: list[str] = [self.primary, self.standby]
        self._standbys = 0
        self.pg_ip = ""
        self.router_port = free_port()
        self.router_host = f"127.0.0.1:{self.router_port}"
        self.router: Proc | None = None
        self.router_pg: FaultProxy | None = None
        self.cell_token = self.cell_sha = ""
        self.operator_token = ""
        self.operator_sha = ""

    # -- environment ----------------------------------------------------------------------

    def base_env(self) -> dict[str, str]:
        return {
            **super().base_env(),
            "LOOM_CELL": CELL,
            "LOOM_CELL_ROUTER_URL": f"http://{self.router_host}",
            # The address the cell hands out: its fingerprint must name the host the cell is
            # prepared at (`--host`), the router's.
            "LOOM_PUBLIC_BASE_URL": f"http://{self.router_host}",
        }

    def pg_dsn(self, port: int | None = None, db: str = "loom") -> str:
        """Through a proxy's port, else straight to the current primary."""
        where = f"127.0.0.1:{port}" if port else f"{self.pg_ip}:5432"
        return f"postgres://{PG_USER}:{PG_PASSWORD}@{where}/{db}"

    def cli_env(self, **extra: str) -> dict[str, str]:
        """A command run as the cell's CLI: straight to the stores, LOOM_CELL set and no
        router credential."""
        return super().cli_env(
            **{"LOOM_PG_DSN": self.pg_dsn(), "LOOM_CELL_ROUTER_TOKEN": "", **extra}
        )

    def server_env(self, s: Server) -> dict[str, str]:
        assert s.pg is not None
        return {
            **super().server_env(s),
            "LOOM_PG_DSN": self.pg_dsn(s.pg.port),
            "LOOM_CELL_ROUTER_TOKEN": self.cell_token,
            "LOOM_CELL_PROBE_PORT": str(s.probe_port),
        }

    # -- Postgres ---------------------------------------------------------------------------

    def _ip(self, container: str, network: str) -> str:
        fmt = f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}'
        return self.run(["docker", "inspect", "-f", fmt, container]).stdout.strip()

    def psql(self, container: str, sql: str, db: str = "loom") -> str:
        argv = ["docker", "exec", container, "psql", "-U", PG_USER, "-d", db, "-Atc", sql]
        return self.run(argv, timeout=120).stdout.strip()

    def start_postgres(self) -> None:
        env = {
            **os.environ,
            "LOOM_PG_CONTAINER": self.pg_name,
            "LOOM_PG_HOST_PORT": str(self.pg_port),
        }
        self.run(["bash", "dev/ci_start_postgres.sh"], env=env, timeout=300)
        self.psql(self.primary, "CREATE DATABASE loom_router")
        self.pg_ip = self._ip(self.primary, self.pg_net)

    def kill_primary(self) -> None:
        self.run(["docker", "kill", self.primary])

    def promote(self) -> None:
        self.run(
            ["docker", "exec", "-u", "postgres", self.standby, "bash", "-c"]
            + ['pg_ctl promote -w -D "${PGDATA:-/var/lib/postgresql/data}"'],
            timeout=120,
        )
        self.primary, self.standby = self.standby, ""
        wait_for(
            lambda: self.psql(self.primary, "SELECT pg_is_in_recovery()") == "f", 60, "promotion"
        )

    def switch_pg(self) -> None:
        """Every Postgres proxy relays to the promoted node, and ClickHouse reaches it for
        the SQL surface under the alias `primary`."""
        self.pg_ip = self._ip(self.primary, self.pg_net)
        for name, proxy in self.proxies.proxies.items():
            if name.endswith(":pg"):
                self.proxies.switch(proxy, self.pg_ip, 5432)
        for c in list(self.containers):
            if c != self.primary:
                subprocess.run(
                    ["docker", "network", "disconnect", "-f", self.sql_net, c], capture_output=True
                )
        self.run(["docker", "network", "connect", "--alias", "primary", self.sql_net, self.primary])

    def rebuild_standby(self) -> float:
        """A new synchronous standby cloned from the primary with a fast checkpoint, as the
        script builds the first; seconds until it reports sync_state = 'sync'."""
        self._standbys += 1
        self.standby = f"{self.pg_name}-standby-{self._standbys}"
        self.containers.append(self.standby)
        start = time.monotonic()
        clone = (
            'set -e; export PGDATA="${PGDATA:-/var/lib/postgresql/data}"; rm -rf "$PGDATA"/*;'
            f" until pg_basebackup --checkpoint=fast -h {self.pg_ip} -U replicator"
            ' -D "$PGDATA" -R -X stream; do sleep 1; done;'
            f" echo \"primary_conninfo = 'host={self.pg_ip} user=replicator password=replicator"
            ' application_name=loom_standby\'" >> "$PGDATA/postgresql.auto.conf";'
            ' chmod 700 "$PGDATA"; exec postgres -D "$PGDATA"'
        )
        image = os.environ.get("LOOM_PG_IMAGE", "postgres:16")
        self.run(
            ["docker", "run", "-d", "--name", self.standby, "--network", self.pg_net]
            + ["--user", "postgres", "-e", "PGPASSWORD=replicator", "--entrypoint", "bash"]
            + [image, "-c", clone]
        )
        sync = "SELECT sync_state FROM pg_stat_replication WHERE application_name = 'loom_standby'"
        wait_for(lambda: self.psql(self.primary, sync) == "sync", 600, "the new standby", 0.5)
        return time.monotonic() - start

    def ch_container(self, replica: int) -> str:
        argv = ["docker", "compose", "-p", self.ch_project, "-f", str(COMPOSE), "ps", "-q"]
        return self.run([*argv, f"ch-{replica}"]).stdout.strip()

    def start_clickhouse(self) -> None:
        super().start_clickhouse()
        self.run(["docker", "network", "create", self.sql_net])
        self.run(["docker", "network", "connect", "--alias", "primary", self.sql_net, self.primary])
        for replica in (1, 2):
            self.run(["docker", "network", "connect", self.sql_net, self.ch_container(replica)])

    # -- processes --------------------------------------------------------------------------

    def start_server(self, name: str, *, workers: str | None = None, cell: bool = True) -> None:
        s = self.servers[name]
        if workers is not None:
            s.workers = workers
        env = self.server_env(s)
        if not cell:
            env["LOOM_CELL"] = ""
        self._launch(s, env)

    # -- what the steps read ----------------------------------------------------------------

    def holder(self) -> str:
        return self._server_of(
            self.psql(
                self.primary,
                f"SELECT holder FROM loom.leases WHERE name = '{ELECTION}' "
                "AND renewed_at + make_interval(secs => ttl_s) > now()",
            )
        )

    def lease_term(self) -> str:
        """The term's fencing token, larger for every later term."""
        return self.psql(self.primary, f"SELECT token FROM loom.leases WHERE name = '{ELECTION}'")

    def org_deletion_step(self, org: str) -> str:
        return self.psql(self.primary, f"SELECT step FROM loom.org_deletions WHERE org = '{org}'")

    def deletion_record(self, org: str) -> str:
        return self.psql(
            self.primary, f"SELECT d_s, stop_from FROM loom.org_deletions WHERE org = '{org}'"
        )

    def owed(self, orgs: tuple[str, ...]) -> int:
        """The rows of `orgs` still owed ClickHouse: deliveries, markers and staged
        vectors."""
        listed = ", ".join(f"'{o}'" for o in orgs)
        counts = " + ".join(f"(SELECT count(*) FROM {t} WHERE org IN ({listed}))" for t in _OWED)
        return int(self.psql(self.primary, f"SELECT {counts}") or 0)

    def retirements_owed(self) -> int:
        sql = "SELECT count(*) FROM loom.content_key_retirements WHERE owed_since IS NOT NULL"
        return int(self.psql(self.primary, sql) or 0)

    def markers(self, orgs: tuple[str, ...]) -> int:
        """The unconfirmed-publication markers of `orgs`."""
        listed = ", ".join(f"'{o}'" for o in orgs)
        sql = f"SELECT count(*) FROM loom.memory_unconfirmed WHERE org IN ({listed})"
        return int(self.psql(self.primary, sql) or 0)

    def leakage_env(self) -> dict[str, str]:
        return {**super().leakage_env(), "LOOM_PG_DSN": self.pg_dsn()}

    # -- setup ------------------------------------------------------------------------------

    def setup(self) -> dict[str, float]:
        times: dict[str, float] = {}
        start = time.monotonic()
        self.start_postgres()
        self.start_clickhouse()
        times["stores"] = time.monotonic() - start
        self._start_helpers()
        self._add_ch_proxies()
        for s in self.servers.values():
            s.pg = self.proxies.add(f"{s.name}:pg", self.pg_ip, 5432, tap=True)
        self.router_pg = self.proxies.add("router:pg", self.pg_ip, 5432)
        self._plan_workers()
        boot = time.monotonic()
        bootstrap = self.cli_env(LOOM_CELL="")
        self.loom("migrate", env=bootstrap, timeout=BOOT_S)
        argv = [sys.executable, "-m", "tests.integration._prepared_authority"]
        self.run(argv, env=bootstrap, timeout=BOOT_S)
        times["migrate"] = time.monotonic() - boot
        self._start_router()
        self._prepare_and_attach()
        times["setup"] = time.monotonic() - start
        return times

    def _start_router(self) -> None:
        assert self.router_pg is not None
        self.cell_token, self.cell_sha = new_credential("lcr_")
        self.operator_token, self.operator_sha = new_credential("lco_")
        a = self.servers["A"]
        env = {
            **self.base_env(),
            "LOOM_CELL": "",
            "LOOM_PG_DSN": "",
            "LOOM_CELL_ROUTER_TOKEN": "",
            "LOOM_ROUTER_PG_DSN": self.pg_dsn(self.router_pg.port, "loom_router"),
            "LOOM_ROUTER_OPERATOR_SHA256": self.operator_sha,
            "LOOM_ROUTER_SHARED_HOST": self.router_host,
            "LOOM_ROUTER_UPSTREAM_URL": a.url,
            "LOOM_ROUTER_UPSTREAM_PROBE_URL": f"http://127.0.0.1:{a.probe_port}",
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:router",
        }
        self.loom(
            "router", "migrate", env={**env, "LOOM_ROUTER_PG_DSN": self.pg_dsn(db="loom_router")}
        )
        argv = [sys.executable, "-m", "uvicorn", "server.router.app:build_app", "--factory"]
        argv += ["--host", "127.0.0.1", "--port", str(self.router_port), "--log-level", "warning"]
        self.router = Proc("router", argv, env, self.logs)
        self.router.start()
        self.extras.append(self.router)
        wait_for(lambda: answers(self.router_port, "/livez"), 120, "the router")

    def operator_env(self) -> dict[str, str]:
        return self.cli_env(LOOM_ROUTER_OPERATOR_TOKEN=self.operator_token)

    def _prepare_and_attach(self) -> None:
        """The deployment becomes the router's first and only cell: prepare while it serves
        with LOOM_CELL unset, then every server with LOOM_CELL set, then attach once
        processes that ran unset have aged out."""
        self.start_server("A", cell=False)
        self.loom(
            "cell",
            "prepare",
            "--cell",
            CELL,
            "--host",
            self.router_host,
            "--credential-sha256",
            self.cell_sha,
            "--wait",
            "120",
            env=self.operator_env(),
        )
        self.stop_server("A")
        for name in self.servers:
            self.start_server(name)
        time.sleep(float(self.facts["window_s"]))
        self.loom(
            "cell",
            "attach",
            "--cell",
            CELL,
            "--ch-allow-user",
            CH_USER,
            env=self.operator_env(),
            timeout=900,
        )

    def start_mirror_sender(self) -> Proc | None:
        """The security mirrors' sender a deployment's worker process holds, for the run in
        which no server runs workers (ci.yml tenant-isolation, Postgres legs)."""
        a = self.servers["A"]
        env = self.server_env(a)
        proc = Proc("mirror-sender", [sys.executable, "dev/ci_mirror_sender.py"], env, self.logs)
        proc.start()
        self.extras.append(proc)
        return proc

    # -- teardown ---------------------------------------------------------------------------

    def teardown(self) -> None:
        super().teardown()
        for c in self.containers:
            subprocess.run(["docker", "rm", "-f", "-v", c], capture_output=True)
        for net in (self.sql_net, self.pg_net):
            subprocess.run(["docker", "network", "rm", net], capture_output=True)


class LiteDeployment(Deployment):
    """Loom Lite: server A is the one process, on embedded chDB in a directory of the run,
    serving the workers too. The harness answers the ClickHouse HTTP protocol over the same
    engine, which the gate's reads use; a restart keeps the app's address and gives the
    endpoint a new port."""

    profile = "lite"

    def __init__(self, run_id: str, out: Path) -> None:
        super().__init__(run_id, out)
        self.servers = {"A": Server("A", 1, "on", 0)}
        self.data = Path(tempfile.mkdtemp(prefix=f"loom-fault-{run_id}-lite-"))
        self.password = secrets.token_hex(16)
        self.ready = self.data / "ready.json"
        self.ch_port = 0

    @property
    def ch_ports(self) -> tuple[int, ...]:
        return (self.ch_port,)

    def cli_env(self, **extra: str) -> dict[str, str]:
        return {
            **self.base_env(),
            "LOOM_CH_HOST": "127.0.0.1",
            "LOOM_CH_PORT": str(self.ch_port),
            "LOOM_CH_PASSWORD": self.password,
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:cli",
            **extra,
        }

    def server_env(self, s: Server) -> dict[str, str]:
        return {
            **self.base_env(),
            "LOOM_BACKGROUND_WORKERS": s.workers,
            "LOOM_INSTANCE_LABEL": f"fault-gate:{self.run_id}:{s.name}",
            "LOOM_IT_SHIM_PASSWORD": self.password,
            "LOOM_IT_READY": str(self.ready),
            "LOOM_IT_PORT": str(s.port),
        }

    def _launch(self, s: Server, env: dict[str, str]) -> None:
        self.ready.unlink(missing_ok=True)
        argv = [sys.executable, "-m", "tests.integration._lite_server", "--serve"]
        s.proc = Proc(f"server-{s.name}", [*argv, str(self.data / "data")], env, self.logs)
        s.proc.start()
        wait_for(lambda: self._ready(s), BOOT_S, "the Lite process", 0.5)
        self.ch_port = int(json.loads(self.ready.read_text())["ch_port"])

    def _ready(self, s: Server) -> bool:
        if s.proc is not None and not s.proc.alive():
            raise GateError(f"the Lite process exited; see logs/{s.proc.log.name}")
        return self.ready.exists() and bool(self.ready.read_text())

    def setup(self) -> dict[str, float]:
        start = time.monotonic()
        self._start_helpers()
        self.start_server("A")
        took = time.monotonic() - start
        return {"stores": 0.0, "migrate": took, "setup": took}

    def teardown(self) -> None:
        super().teardown()
        shutil.rmtree(self.data, ignore_errors=True)


SHARD_CONFIG = ROOT / "dev" / "clickhouse-shard"
SHARDS = ("pooled-1", "pooled-2", "dedicated")


class ContentDeployment(PostgresDeployment):
    """The Postgres deployment beside its content shards, each a ClickHouse container
    reached straight at a port of its own."""

    profile = "content"

    def __init__(self, run_id: str, out: Path) -> None:
        super().__init__(run_id, out)
        self.shard_ports: dict[str, int] = {}
        # The search statements I4 has judged, and when the shards were last read.
        self._judged: set[str] = set()
        self._read_at = 0

    def base_env(self) -> dict[str, str]:
        # The cell's own number: a cell issues no content id under 0.
        return {**super().base_env(), "LOOM_CELL_NUMBER": "1"}

    def shard_container(self, shard: str) -> str:
        return f"loom-fault-{self.run_id}-shard-{shard}"

    def setup(self) -> dict[str, float]:
        start = time.monotonic()
        self.start_shards()
        took = time.monotonic() - start
        times = super().setup()
        return {**times, "shards": took, "setup": times["setup"] + took}

    def start_shards(self) -> None:
        image = os.environ.get("LOOM_CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:latest")
        config = "/etc/clickhouse-server"
        for shard in SHARDS:
            name = self.shard_container(shard)
            argv = ["docker", "run", "-d", "--name", name, "--memory", "1536m"]
            argv += ["-e", f"CLICKHOUSE_USER={CH_USER}", "-e", f"CLICKHOUSE_PASSWORD={CH_PASSWORD}"]
            argv += ["-v", f"{SHARD_CONFIG / 'storage.xml'}:{config}/config.d/shard-storage.xml:ro"]
            argv += ["-v", f"{SHARD_CONFIG / 'profile.xml'}:{config}/users.d/shard-profile.xml:ro"]
            self.containers.append(name)
            self.run([*argv, "-p", "127.0.0.1::8123", image])
            address = self.run(["docker", "port", name, "8123/tcp"]).stdout.split()[0]
            self.shard_ports[shard] = int(address.rsplit(":", 1)[1])
        for shard, port in self.shard_ports.items():
            wait_for(functools.partial(answers, port), 120, f"shard {shard}")
        self._read_at = int(time.time())

    def shard_query(
        self, shard: str, sql: str, settings: dict[str, Any] | None = None, **params: Any
    ) -> list[tuple[Any, ...]]:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host="127.0.0.1",
            port=self.shard_ports[shard],
            username=CH_USER,
            password=CH_PASSWORD,
        )
        try:
            result = client.query(sql, parameters=params, settings=settings)
            return [tuple(r) for r in result.result_rows]
        finally:
            client.close()

    def search_reads(self) -> tuple[list[cold_reads.Statement], list[cold_reads.SourceRead]]:
        since, self._read_at = self._read_at, int(time.time())
        statements: list[cold_reads.Statement] = []
        reads: list[cold_reads.SourceRead] = []
        for shard in SHARDS:
            # The two logs the reads below scan: a flush of every log can outlast its bound.
            self.shard_query(shard, "SYSTEM FLUSH LOGS query_log, filesystem_cache_log")
            ops = list(cold_reads.SEARCH_OPS)
            rows = self.shard_query(shard, cold_reads.STATEMENTS, since=since, ops=ops)
            found = [cold_reads.Statement(shard, *r) for r in rows if r[0] not in self._judged]
            self._judged.update(s.query_id for s in found)
            statements += found
            if found:
                # A statement's reads come after its start, which may precede `since`.
                first = int(min(s.start for s in found))
                ids = [s.query_id for s in found]
                rows = self.shard_query(shard, cold_reads.SOURCE_READS, since=first, query_ids=ids)
                reads += [cold_reads.SourceRead(shard, *r) for r in rows]
        return statements, reads

    def plant_cold_read(self) -> str:
        shard = SHARDS[0]
        for sql in (
            "CREATE DATABASE IF NOT EXISTS fg_plant",
            "CREATE TABLE IF NOT EXISTS fg_plant.vector_codes (list UInt16, chunk UInt64,"
            " b Array(UInt64)) ENGINE = MergeTree ORDER BY (list, chunk)",
            "INSERT INTO fg_plant.vector_codes SELECT number % 64, number, [number]"
            " FROM numbers(10000)",
            "SYSTEM DROP FILESYSTEM CACHE",
            "SYSTEM DROP MARK CACHE",
        ):
            self.shard_query(shard, sql)
        query_id = f"fg-plant-{self.run_id}"
        settings = {"log_comment": f"knowledge.search {query_id}", "query_id": query_id}
        sql = "SELECT count() FROM fg_plant.vector_codes WHERE NOT ignore(b)"
        self.shard_query(shard, sql, settings)
        return query_id


PROFILES: dict[str, type[Deployment]] = {
    "postgres": PostgresDeployment,
    "clickhouse": ClickHouseDeployment,
    "lite": LiteDeployment,
    "content": ContentDeployment,
}


def _quietly(action: Callable[[], Any]) -> None:
    try:
        action()
    except Exception as e:  # noqa: BLE001 — teardown removes everything else past one failure
        print(f"teardown: {type(e).__name__}: {e}", file=sys.stderr)


def _used_gb() -> float:
    info = dict(
        (line.split(":")[0], int(line.split()[1]))
        for line in Path("/proc/meminfo").read_text().splitlines()
    )
    return (info["MemTotal"] - info["MemAvailable"]) / 1048576
