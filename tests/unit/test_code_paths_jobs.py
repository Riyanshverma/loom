"""Under the Postgres authority the apply of a shipped index writes through a code store
whose every ClickHouse insert and statement is sent under the run's lease, renewed for
it (`pg_paths_jobs._index_store`), while its reads take no lease; the job's store
answers the apply's batch reads from the job, its parts by the hash each recorded; and a
run the pass's deadline would cut hands its job back, the pass then starting no entry's
history bound
(server/code/store/index/pg_paths_jobs.py, server/code/workers/paths_apply.py)."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from server.code.app.index import paths_apply as apply
from server.code.store.index import pg_paths_jobs, pg_scip_jobs
from server.code.workers import paths_apply as worker
from server.core import ch, jobs
from tests.unit import code_paths_kit as kit

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = kit.ORG, kit.NS
BATCH = "00000000-0000-0000-0000-000000000001"


class _Client:
    """Records each call and whether it ran inside the lease."""

    def __init__(self) -> None:
        self.inside = False
        self.calls: list[tuple[str, bool]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.calls.append((f"insert {table}", self.inside))

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append(("execute", self.inside))

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.calls.append(("query_one", self.inside))
        return {"v": 1} if "max(version)" in sql else None


class _Embedder:
    model_name = kit.MODEL


async def _nothing(*_: Any, **__: Any) -> None:
    return None


async def _not_erased(*_: Any, **__: Any) -> bool:
    return False


def _job(**payload: Any) -> jobs.Job:
    return jobs.Job(
        org=ORG,
        id=pg_paths_jobs.job_id(pg_paths_jobs.KIND, BATCH, NS),
        kind=pg_paths_jobs.KIND,
        namespace=NS,
        payload={"batch_id": BATCH, **payload},
        attempts=1,
        token=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        deadline=0.0,
    )


def test_every_write_goes_under_the_lease_and_no_read_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    leases = 0

    @contextlib.asynccontextmanager
    async def leased() -> AsyncIterator[None]:
        nonlocal leases
        leases += 1
        client.inside = True
        try:
            yield
        finally:
            client.inside = False

    monkeypatch.setattr(pg_paths_jobs, "get_client", lambda: client)
    store = pg_paths_jobs._index_store(leased)

    async def run() -> None:
        await store.set_state(ORG, NS, "git_head", "c" * 40)
        await store.insert_rows("code_index_state_extra", [{"org": ORG}])
        await store._ch.execute("SELECT 1")
        assert await store.get_state(ORG, NS, "git_head") == ""

    asyncio.run(run())
    assert ("insert loom.code_index_state", True) in client.calls
    assert ("insert loom.code_index_state_extra", True) in client.calls
    assert ("execute", True) in client.calls
    assert all(not inside for call, inside in client.calls if call == "query_one")
    assert leases == 3  # a lease of its own for each write


def _callee(func: ast.expr, tree: ast.Module, module: str) -> tuple[str, str]:
    """(module, function) a call in `module` names: a function the module imports, a
    function of a module it imports (`class_index.write_rows`) or one of its own."""
    imported = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }
    if isinstance(func, ast.Name):
        target = imported.get(func.id, f"{module}.{func.id}")
    else:
        owner = func.value if isinstance(func, ast.Attribute) else None
        assert isinstance(owner, ast.Name) and owner.id in imported, (
            f"{module} passes its client to {ast.unparse(func)}"
        )
        target = f"{imported[owner.id]}.{func.attr}"
    path, name = target.rsplit(".", 1)
    return path, name


def _handed_to(call: ast.Call, is_client: Callable[[ast.expr], bool]) -> list[int | str]:
    """The positions and the keywords at which a call passes the client. A client after a
    splat has no position the test can name, so the call fails the test."""
    positions = [i for i, arg in enumerate(call.args) if is_client(arg)]
    before = call.args[: max(positions, default=0)]
    assert not any(isinstance(arg, ast.Starred) for arg in before), ast.unparse(call)
    return positions + [
        keyword.arg for keyword in call.keywords if keyword.arg and is_client(keyword.value)
    ]


def _handed_client(tree: ast.Module, module: str) -> set[tuple[str, str, int | str]]:
    """(module, function, argument) of each function a store module passes its client to,
    the argument its position or keyword."""
    return {
        (*_callee(node.func, tree, module), argument)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for argument in _handed_to(node, lambda arg: ast.unparse(arg) == "self._ch")
    }


def _client_calls(module: str, function: str, argument: int | str) -> set[str]:
    """The methods `function` of `module` calls on the client it takes as `argument` (a
    position or a keyword), under its own name or one it assigns it to (`client = ch or
    _default_client()`), and the ones each function it passes the client on to calls."""
    tree = ast.parse((ROOT / (module.replace(".", "/") + ".py")).read_text())
    defs = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == function
    ]
    assert len(defs) == 1, f"{module} defines no function {function}"
    args = defs[0].args
    positional = [*args.posonlyargs, *args.args]
    names = {positional[argument].arg if isinstance(argument, int) else argument}
    assert names <= {a.arg for a in [*positional, *args.kwonlyargs]}, (module, function)

    def is_client(expr: ast.expr) -> bool:
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            expr = expr.values[0]  # `ch or _default_client()`
        return isinstance(expr, ast.Name) and expr.id in names

    nodes = list(ast.walk(defs[0]))
    aliases = [
        n
        for n in nodes
        if isinstance(n, ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], ast.Name)
        and is_client(n.value)
    ]
    names |= {cast(ast.Name, n.targets[0]).id for n in aliases}
    calls = [n for n in nodes if isinstance(n, ast.Attribute) and is_client(n.value)]
    called = {n.attr for n in calls}
    passed = [(n, a) for n in nodes if isinstance(n, ast.Call) for a in _handed_to(n, is_client)]
    for call, handed in passed:
        called |= _client_calls(*_callee(call.func, tree, module), handed)
    loads = [n for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)]
    uses = [n for n in loads if n.id in names]
    # any other use passes the client on in a way this test cannot follow
    assert len(uses) == len(aliases) + len(calls) + len(passed), (
        f"{module}.{function} passes its client on"
    )
    return called


def test_the_leased_client_serves_every_client_method_the_code_store_calls() -> None:
    """The leased client serves the methods it names and no other: a store method that
    called another one would fail rather than write past the lease. Every client method
    the code store calls is one it serves, and so is every one the functions it passes
    its client to call on it, and the functions they pass it on to."""
    called: set[str] = set()
    handed: set[tuple[str, str, int | str]] = set()
    for path in (ROOT / "server/code/store").rglob("*.py"):
        text = path.read_text()
        module = path.relative_to(ROOT).with_suffix("").as_posix().replace("/", ".")
        called |= set(re.findall(r"\._ch\.(\w+)", text))
        handed |= _handed_client(ast.parse(text), module)
    names = {name for _, name, _ in handed}
    assert {"next_version", "query_all_sliced", "write_rows", "nearest"} <= names
    for module, function, argument in handed:
        called |= _client_calls(module, function, argument)
    served = {"query_one", "query_all", "insert", "execute"}
    assert called and called <= served, called - served
    leased = pg_paths_jobs._LeasedWrites(object(), contextlib.nullcontext)
    public = {name for name in vars(ch.CHClient) if not name.startswith("_")}
    assert {name for name in public if hasattr(leased, name)} == served


def test_the_job_store_reads_no_other_namespaces_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg_paths_jobs, "get_client", _Client)
    store = pg_paths_jobs.JobBatches(jobs.Held(_job()), 60)
    with pytest.raises(ValueError):
        asyncio.run(store.older_paths_batch_ready(ORG, "code-y", datetime(2026, 1, 1)))


async def test_the_apply_reads_the_part_its_job_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """No part lease guards an upload under the Postgres authority, so ClickHouse can hold
    two rows of one part number: the one the job recorded the hash of, and a later upload
    of other content, which the job refused. The apply reads the recorded one."""
    store = kit.MemoryStore()
    cfg = kit.entry()
    taken = kit.snapshot("src/a.py", ("f", "def f():\n    return 1\n"))
    head, payloads = kit.parts([taken], cfg=cfg)
    store.stage(BATCH, head, payloads)
    _, others = kit.parts([kit.snapshot("src/a.py", ("g", "def g():\n    return 2\n"))], cfg=cfg)
    recorded = store.parts[(ORG, NS, BATCH)][0]
    rows = [  # oldest first: the recorded row, then the refused upload's
        {"seq": 0, "payload": recorded[0], "payload_hash": recorded[1]},
        {
            "seq": 0,
            "payload": others[0],
            "payload_hash": hashlib.sha256(others[0].encode()).hexdigest(),
        },
    ]

    class _Parts:
        """code_paths_parts with both rows; every other read and write is the store's."""

        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        async def paths_parts_named(
            self, org: str, ns: str, batch_id: str, parts: dict[int, str]
        ) -> list[dict[str, Any]]:
            return [r for r in rows if parts.get(r["seq"]) == r["payload_hash"]]

    async def recorded_parts(job: jobs.Job) -> dict[int, pg_scip_jobs.Recorded]:
        return {0: pg_scip_jobs.Recorded(recorded[1], len(recorded[0]), None)}

    async def save(job: jobs.Job, payload: Any, **_: Any) -> jobs.Job:
        return job

    monkeypatch.setattr(pg_paths_jobs, "_index_store", lambda leased: _Parts())
    monkeypatch.setattr(pg_scip_jobs, "recorded_parts", recorded_parts)
    monkeypatch.setattr(jobs, "save", save)
    monkeypatch.setattr(apply, "bootstrap_embedder", lambda: None)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Embedder)
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _nothing)
    monkeypatch.setattr("server.code.app.index.erasing.being_erased", _not_erased)
    monkeypatch.setattr(apply, "repo_for_namespace", lambda org, ns: cfg)

    jobs_store = pg_paths_jobs.JobBatches(jobs.Held(_job(parts_in="clickhouse")), 60)
    batch = store.batch(BATCH)
    outcome = await apply.apply_batch(
        jobs_store.index, cfg, batch, batches=jobs_store, stop_after=float("inf")
    )
    assert outcome == "applied" and jobs_store.ended == ("applied", "")
    assert [r["name"] for r in store.live("code_symbols", ORG, NS)] == ["f"]


async def test_a_run_the_pass_deadline_would_cut_is_handed_back_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A round still running when the pass's deadline nears (a slow embedder) is cancelled
    before the supervisor's deadline cancels the pass, and its job is handed back, due at
    once, so the run does not count toward the runs a batch may stop in."""
    ended: list[tuple[str, float]] = []

    async def settle(*_: Any) -> Any:
        await asyncio.sleep(60)  # a round longer than the rest of the pass

    @contextlib.asynccontextmanager
    async def renewed(job: jobs.Job, lease_s: float) -> AsyncIterator[jobs.Held]:
        yield jobs.Held(job)

    async def hand_back(job: jobs.Job, reason: str, *, delay_s: float) -> None:
        ended.append((reason, delay_s))

    monkeypatch.setattr(worker, "_settle", settle)
    monkeypatch.setattr(jobs, "renewed", renewed)
    monkeypatch.setattr(pg_paths_jobs, "hand_back", hand_back)
    result = worker.CodePathsApplyResult()
    cut_at = asyncio.get_running_loop().time() + 0.05
    await asyncio.wait_for(worker._run_job(_job(), [], result, float("inf"), cut_at), 5)
    assert ended == [(worker._PASS_ENDS, 0)] and result.partial


async def test_a_pass_past_the_cut_reads_the_backlog_and_hands_the_bounds_its_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a pass past the cut, shortly before its deadline, still
    reads the backlog, so the gauges stay while every pass is cut, and hands the bound pass
    the cut its runs had, past which that pass starts no entry."""
    after: list[str] = []
    cuts: list[float] = []

    async def run_jobs(result: Any, refused: list[str], stop_after: float, cut_at: float) -> None:
        cuts.append(cut_at)

    async def read_backlog(*_: Any) -> None:
        after.append("backlog")

    async def publish_bounds(repo: Any, refused: list[str], cut_at: float) -> None:
        after.append("bounds")
        cuts.append(cut_at)

    async def work_refused() -> list[str]:
        return []

    monkeypatch.setattr(worker.pg, "enabled", lambda: True)
    monkeypatch.setattr(worker.org_registry, "work_refused", work_refused)
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _nothing)
    monkeypatch.setattr(worker, "CodeRepo", object)
    monkeypatch.setattr(worker, "_run_jobs", run_jobs)
    monkeypatch.setattr(worker, "_read_backlog", read_backlog)
    monkeypatch.setattr(worker, "_publish_bounds", publish_bounds)
    monkeypatch.setattr(worker, "MAX_PASS_SECONDS", worker._PASS_END_S)  # cut at its start
    await asyncio.wait_for(worker._run(worker.CodePathsApplyResult()), 5)
    assert after == ["backlog", "bounds"]
    assert cuts[0] == cuts[1] <= asyncio.get_running_loop().time()
