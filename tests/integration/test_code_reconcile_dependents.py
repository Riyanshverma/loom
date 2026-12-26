"""A reconcile heal re-resolves the untouched files whose names it changed.

The heal re-ingests a file whose blob moved at the branch head. When that adds or
removes a definition, the files that call it were not touched, so only the dependents
step re-derives them: a declined site binds to a definition the heal added, and an
edge into a definition the heal removed is retired and declined again. Against the
live ClickHouse, a real git repository and the real reconcile; skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_LIB = b"namespace DB {\nint other() { return 1; }\n}\n"
_LIB_HELPER = b"namespace DB {\nint other() { return 1; }\nint helper() { return 2; }\n}\n"
_EDGE_FIELDS = (
    "tier",
    "edge_kind",
    "path",
    "line",
    "from_qualified_name",
    "to_qualified_name",
    "to_symbol_id",
    "confidence",
    "indexed_commit",
)


def _caller(i: int) -> bytes:
    return f"namespace DB {{\nint run{i}() {{ return helper(); }}\n}}\n".encode()


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    _git(tmp_path, "init", "-q")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    cfg = repo_config(
        org=unique_org("heal-deps"),
        namespace=f"code-heal-{os.urandom(4).hex()}",
        git_dir=str(tmp_path / ".git"),
        path_prefixes=("src/",),
        embed_reuse_from="",
    )
    return CodeRepo(), cfg, tmp_path, embedder


async def _index(repo: Any, cfg: Any, embedder: Any, sha: str, paths: list[str]) -> None:
    """The index as the commit walk left it at `sha`, one file after another."""
    from server.code.app.index.gitrepo import show_file
    from server.code.app.index.ingest import ingest_file

    for path in paths:
        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=await show_file(cfg.git_dir, sha, path),
            commit_sha=sha,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )


async def _reconcile(repo: Any, cfg: Any, head: str) -> Any:
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    result = CodeIngestResult()
    with git_text_source(cfg.git_dir, head):
        await ingest_pass._maybe_reconcile(repo, cfg, head, result)
    assert result.errors == []
    return result


async def _drain(repo: Any, cfg: Any, head: str) -> Any:
    """One ingest pass's drain leg for the entry, with the whole pass to spend."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, PassBudget, RepoPass

    result = CodeIngestResult()
    plan = RepoPass(cfg, repo, head, head, False, walk=True)
    await ingest_pass._drain_leg(plan, result, PassBudget(0.0, 1e12))
    return result


async def _owes(repo: Any, cfg: Any, head: str) -> bool:
    """Whether a pass's drain leg visits the entry, by the read that decides it."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import RepoPass

    return await ingest_pass._owes_drain(RepoPass(cfg, repo, head, head, False, walk=True))


async def _helper_id(repo: Any, cfg: Any) -> str:
    (row,) = await repo.symbols_by_name(cfg.org, cfg.namespace, "DB::helper")
    return str(row["symbol_id"])


async def _edges_to(repo: Any, cfg: Any, path: str, symbol_id: str) -> list[dict[str, Any]]:
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    return [e for e in edges if e["to_symbol_id"] == symbol_id]


def _text(value: Any) -> Any:
    """A FixedString column (a commit sha) reads back as bytes."""
    return value.decode() if isinstance(value, bytes) else value


async def _declined(repo: Any, cfg: Any, path: str) -> list[tuple[str, str, int, str]]:
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, path)
    return [
        (m["callee_name"], m["disposition"], int(m["line"]), _text(m["indexed_commit"]))
        for m in misses
    ]


async def test_a_definition_the_heal_adds_binds_an_untouched_callers_declined_site(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched
    result = await _reconcile(repo, cfg, head)

    assert result.healed == 1, "lib.cpp's blob moved: the heal re-ingested it"
    helper = await _helper_id(repo, cfg)
    (edge,) = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert {k: _text(edge[k]) for k in _EDGE_FIELDS} == {
        "tier": "treesitter",
        "edge_kind": "calls",
        "path": "src/caller0.cpp",
        "line": 2,
        "from_qualified_name": "DB::run0",
        "to_qualified_name": "DB::helper",
        "to_symbol_id": helper,
        "confidence": pytest.approx(0.6),  # Float32
        "indexed_commit": head,
    }
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert result.closure_resolved == 1


async def test_a_definition_the_heal_removes_retires_the_untouched_callers_edge(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1

    head = _commit(work, {"src/lib.cpp": _LIB})  # caller0.cpp untouched
    result = await _reconcile(repo, cfg, head)

    assert result.healed == 1
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert result.dependents_reingested == 1 and result.dependents_queued == 0


async def test_a_symbol_rechunk_binds_a_caller_that_sorts_before_the_new_definition(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-chunk re-derives the files in path order, so `a_caller.cpp` resolves before
    `lib.cpp` gains `helper` (here, an older extractor's rows for lib.cpp lack it); the
    edge walk after the symbol walk binds the site before the stamp completes."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.code.domain.extract import extractor_stamp as es
    from server.settings import settings

    repo, cfg, work, embedder = env
    head = _commit(work, {"src/a_caller.cpp": _caller(0), "src/lib.cpp": _LIB_HELPER})
    await _index(repo, cfg, embedder, head, ["src/a_caller.cpp"])
    await ingest_file(
        repo,
        cfg.org,
        cfg.namespace,
        path="src/lib.cpp",
        source=_LIB,
        commit_sha=head,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )
    for key in ("extractor_stamp", *(f"extractor_stamp_{s}" for s in es.STAGES)):
        await repo.set_state(cfg.org, cfg.namespace, key, "old")
    monkeypatch.setattr(es, "extractor_stamp", lambda: "new")
    monkeypatch.setattr(es, "stage_stamps", lambda: dict.fromkeys(es.STAGES, "new"))
    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 10)

    async def rechunk() -> None:
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_rechunk(repo, cfg, head, result)
        assert result.errors == []

    # The caller must resolve before lib.cpp publishes helper, or the edge walk has nothing to fix.
    with monkeypatch.context() as first_walk:
        first_walk.setattr(settings, "code_extractor_rechunk_concurrency", 1)
        await rechunk()
    assert await _declined(repo, cfg, "src/a_caller.cpp") == [("helper", "unresolved", 2, head)]
    embedded: list[str] = []
    for name in ("embed", "embed_many"):
        method = getattr(embedder, name)

        async def counted(*a: Any, _m: Any = method, _n: str = name, **k: Any) -> Any:
            embedded.append(_n)
            return await _m(*a, **k)

        monkeypatch.setattr(embedder, name, counted)
    await rechunk()
    assert embedded == [], "the edge walk writes no chunk, so it embeds nothing"
    (edge,) = await _edges_to(repo, cfg, "src/a_caller.cpp", await _helper_id(repo, cfg))
    assert _text(edge["indexed_commit"]) == head
    assert await _declined(repo, cfg, "src/a_caller.cpp") == []
    state = await repo.all_state(cfg.org, cfg.namespace)
    assert state["extractor_stamp"]["value"] == "new"


async def test_the_heals_dependents_keep_the_cap_and_queue_the_overflow(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from server.code.app.index import dependents
    from server.settings import settings

    repo, cfg, work, embedder = env
    callers = [f"src/caller{i}.cpp" for i in range(3)]
    first = _commit(
        work, {"src/lib.cpp": _LIB_HELPER} | {p: _caller(i) for i, p in enumerate(callers)}
    )
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", *callers])
    helper = await _helper_id(repo, cfg)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 1)

    head = _commit(work, {"src/lib.cpp": _LIB})
    result = await _reconcile(repo, cfg, head)

    assert (result.dependents_reingested, result.dependents_queued) == (1, 2)
    assert await _edges_to(repo, cfg, callers[0], helper) == [], "the first under the cap"
    for path in callers[1:]:
        assert len(await _edges_to(repo, cfg, path, helper)) == 1, "left for the queue"
    queued, detail = await dependents.read_pending(repo, cfg.org, cfg.namespace)
    assert queued == callers[1:] and detail["head"] == head[:12]
    state = await repo.all_state(cfg.org, cfg.namespace)
    assert json.loads(state["reconcile"]["detail"])["dependents_pending"] == 2

    # the next pass's drain leg takes the queue
    drained = await _drain(repo, cfg, head)
    assert drained.dependents_drained == 2
    for path in callers:
        assert await _edges_to(repo, cfg, path, helper) == []
        assert await _declined(repo, cfg, path) == [("helper", "unresolved", 2, head)]
    assert (await dependents.read_pending(repo, cfg.org, cfg.namespace))[0] == []


async def _reconcile_detail(repo: Any, cfg: Any) -> dict[str, Any]:
    import json

    state = await repo.all_state(cfg.org, cfg.namespace)
    detail: dict[str, Any] = json.loads(state["reconcile"]["detail"])
    return detail


async def test_a_definition_a_gone_path_retired_releases_the_untouched_callers_edge(env) -> None:
    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1

    _git(work, "rm", "-q", "src/lib.cpp")  # caller0.cpp untouched
    _git(work, "commit", "-qm", "drop lib")
    head = _git(work, "rev-parse", "HEAD")
    result = await _reconcile(repo, cfg, head)

    detail = await _reconcile_detail(repo, cfg)
    assert (detail["gone"], detail["gone_tombstoned"], detail["healed"]) == (1, 1, 0), (
        "lib.cpp's row recorded its blob, so the head tree judged it gone and the "
        "reconcile tombstoned it"
    )
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert result.dependents_reingested == 1


async def test_a_definition_the_backfill_adds_binds_an_untouched_callers_declined_site(
    env,
) -> None:
    repo, cfg, work, embedder = env
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, head, ["src/caller0.cpp"])  # the walk never reached lib.cpp
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]

    result = await _reconcile(repo, cfg, head)

    detail = await _reconcile_detail(repo, cfg)
    assert (detail["missing"], detail["backfilled"], detail["healed"]) == (0, 1, 0)
    helper = await _helper_id(repo, cfg)
    (edge,) = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert (
        _text(edge["to_qualified_name"]),
        edge["confidence"],
        _text(edge["indexed_commit"]),
    ) == (
        "DB::helper",
        pytest.approx(0.6),
        head,
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert result.closure_resolved == 1


class _Killed(BaseException):
    """The worker dies: nothing after this point runs, no handler catches it."""


async def test_a_worker_killed_between_the_heal_and_its_dependents_refreshes_the_callers_on_restart(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with git_text_source(cfg.git_dir, head), pytest.raises(_Killed):
            await ingest_pass._maybe_reconcile(repo, cfg, head, CodeIngestResult())
    helper = await _helper_id(repo, cfg)  # the heal's rows are durable
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == []
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    restarted = await _reconcile(repo, cfg, head)

    assert restarted.healed == 0, "lib.cpp is no longer stale: the restart heals nothing"
    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the restart binds the caller's declined site"
    assert (_text(edges[0]["to_qualified_name"]), edges[0]["confidence"]) == (
        "DB::helper",
        pytest.approx(0.6),
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert restarted.closure_resolved == 1
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_the_previous_builds_queue_write_keeps_a_killed_heals_record(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During a rolling upgrade the previous build still drains and enqueues the
    dependents queue, and its writer rewrites the queue's row knowing nothing of the
    record. A worker of this build killed between its heal and its step keeps its
    record through that write, and the restart binds the caller from it."""
    import json
    import time

    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with git_text_source(cfg.git_dir, head), pytest.raises(_Killed):
            await ingest_pass._maybe_reconcile(repo, cfg, head, CodeIngestResult())
    # The previous build's `write_pending`, as its drain or enqueue writes the row.
    await repo.set_state(
        cfg.org,
        cfg.namespace,
        dependents.PENDING_KEY,
        "0",
        detail=json.dumps(
            {"at": int(time.time()), "head": head[:12], "paths": [], "dropped_total": 0}
        ),
    )
    helper = await _helper_id(repo, cfg)
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    restarted = await _reconcile(repo, cfg, head)

    assert restarted.healed == 0, "lib.cpp is no longer stale: the restart heals nothing"
    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the restart binds the caller's declined site from the record"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"


async def test_a_dependents_step_that_fails_is_run_again_by_the_next_reconcile(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    first = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    helper = await _helper_id(repo, cfg)
    head = _commit(work, {"src/lib.cpp": _LIB})  # caller0.cpp untouched

    async def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("ch down")

    failed = CodeIngestResult()
    with monkeypatch.context() as m:
        m.setattr(dependents, "run_for_commit", down)
        with git_text_source(cfg.git_dir, head):
            await ingest_pass._maybe_reconcile(repo, cfg, head, failed)
    assert failed.healed == 1 and any("dependents: RuntimeError" in e for e in failed.errors)
    assert len(await _edges_to(repo, cfg, "src/caller0.cpp", helper)) == 1, "nothing ran"

    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    again = await _reconcile(repo, cfg, head)

    assert again.healed == 0
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == [], "no edge outlives it"
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, head)]
    assert again.dependents_reingested == 1
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_cli_heal_killed_before_its_dependents_leaves_them_to_the_next_run(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom code reconcile --heal` records what it is about to heal as the worker's
    reconcile does: killed between the heal and the dependents step, the next run
    finds nothing stale and still binds the caller from the record."""
    import argparse
    from unittest.mock import AsyncMock

    from server.cli import code_maintenance
    from server.code.app.index import dependents, gitrepo, reconcile

    repo, cfg, work, embedder = env
    monkeypatch.setattr(embedder, "model_name", "cli-heal-model")  # not the fallback's name
    first = _commit(work, {"src/lib.cpp": _LIB, "src/caller0.cpp": _caller(0)})
    await _index(repo, cfg, embedder, first, ["src/lib.cpp", "src/caller0.cpp"])
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched
    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    args = argparse.Namespace(heal=True, no_fetch=True, max_commits=50, show=0, limit=0)

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with pytest.raises(_Killed):
            await code_maintenance._reconcile(args)
    helper = await _helper_id(repo, cfg)  # the heal's rows are durable
    assert await _edges_to(repo, cfg, "src/caller0.cpp", helper) == []
    assert await _declined(repo, cfg, "src/caller0.cpp") == [("helper", "unresolved", 2, first)]

    assert await code_maintenance._reconcile(args) == 0

    edges = await _edges_to(repo, cfg, "src/caller0.cpp", helper)
    assert len(edges) == 1, "the next run binds the caller's declined site"
    assert (_text(edges[0]["to_qualified_name"]), edges[0]["confidence"]) == (
        "DB::helper",
        pytest.approx(0.6),
    )
    assert await _declined(repo, cfg, "src/caller0.cpp") == [], "the declined site is retired"
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


def _reexport_files(lang: str, target: str) -> dict[str, bytes]:
    if lang == "py":
        return {
            "src/lib/a.py": b"def save():\n    return 1\n",
            "src/lib/b.py": b"def save():\n    return 2\n",
            "src/lib/__init__.py": f"from .{target} import save as save\n".encode(),
            "src/app.py": b"from lib import save\n\ndef run():\n    return save()\n",
        }
    return {
        "src/lib/a.ts": b"export function save() { return 1 }\n",
        "src/lib/b.ts": b"export function save() { return 2 }\n",
        "src/lib/index.ts": f'export {{ save }} from "./{target}";\n'.encode(),
        "src/app.ts": b'import { save } from "./lib";\nexport function run() { return save() }\n',
    }


async def _importer_edges(repo: Any, cfg: Any, path: str, target: str) -> set[tuple[Any, ...]]:
    """The live graph, excluding write times and the revision of each unchanged edge."""
    rows = await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
    assert [r["to_qualified_name"] for r in rows if r["edge_kind"] == "calls"] == [
        f"src.lib.{target}::save"
    ]
    assert await _declined(repo, cfg, path) == []
    fields = (*_EDGE_FIELDS[:-1], "from_symbol_id")
    return {tuple(row[key] for key in fields) for row in rows}


@pytest.mark.parametrize("lang", ["ts", "py"])
async def test_repointing_a_reexport_matches_a_clean_index_and_survives_a_revert(
    env,
    monkeypatch: pytest.MonkeyPatch,
    lang: str,
) -> None:
    from dataclasses import replace

    from server.code.app.index import dependents
    from server.code.app.index.pass_budget import git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    first_files = _reexport_files(lang, "a")
    caller = f"src/app.{lang}"
    first = _commit(work, first_files)
    with git_text_source(cfg.git_dir, first):
        await _index(repo, cfg, embedder, first, list(first_files))
    original = await _importer_edges(repo, cfg, caller, "a")

    # The only changed file forwards a name. Both declarations and the caller stay put.
    final_files = _reexport_files(lang, "b")
    head = _commit(work, final_files)
    clean = replace(cfg, namespace=f"{cfg.namespace}-clean")
    with git_text_source(cfg.git_dir, head):
        await _index(repo, clean, embedder, head, list(final_files))
    expected = await _importer_edges(repo, clean, caller, "b")
    result = await _reconcile(repo, cfg, head)
    assert await _importer_edges(repo, cfg, caller, "b") == expected
    assert (result.healed, result.dependents_reingested) == (1, 1)

    revert = _commit(work, first_files)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 0)
    queued = await _reconcile(repo, cfg, revert)
    assert (queued.dependents_reingested, queued.dependents_queued) == (0, 1)
    assert (await dependents.read_pending(repo, cfg.org, cfg.namespace))[0] == [caller]
    assert await _importer_edges(repo, cfg, caller, "b") == expected
    drained = await _drain(repo, cfg, revert)
    assert drained.dependents_drained == 1
    assert (await dependents.read_pending(repo, cfg.org, cfg.namespace))[0] == []
    assert await _importer_edges(repo, cfg, caller, "a") == original
    assert await _importer_edges(repo, clean, caller, "b") == expected


async def test_same_line_ranges_follow_an_edit_and_retire_with_their_key(env: Any) -> None:
    repo, cfg, work, embedder = env
    path = "src/shape.py"
    header = b"def double(x): return x + x\ndef f():\n    "
    for count, expression in (
        (2, b"double(1); double(2); missing(1); missing(2)"),
        (1, b"double(3); missing(3)"),
        (0, b"pass"),
    ):
        source = header + expression + b"\n"
        sha = _commit(work, {path: source})
        await _index(repo, cfg, embedder, sha, [path])
        scope = (cfg.org, cfg.namespace)
        calls = [
            e
            for e in await repo.live_edges_for_path(*scope, path, "treesitter")
            if e["edge_kind"] == "calls"
        ]
        misses = await repo.live_call_misses_for_path(*scope, path)
        assert len(calls) == len(misses) == int(bool(count))
        if count:
            edge, miss = calls[0], misses[0]
            for row, target in ((edge, b"double"), (miss, b"missing")):
                assert _text(row["indexed_commit"]) == sha
                assert len(row["site_ranges"]) == count
                assert all(
                    source[a:b].startswith(target + b"(") and source[b - 1 : b] == b")"
                    for a, b in row["site_ranges"]
                )
            assert (await repo.live_edges_for_paths(*scope, [path], "treesitter"))[path][0][
                "site_ranges"
            ] == edge["site_ranges"]
            assert (await repo.live_call_misses_for_paths(*scope, [path]))[path][0][
                "site_ranges"
            ] == miss["site_ranges"]
            totals = await repo.callee_site_counts(
                *scope, [edge["from_symbol_id"]], min_confidence=0.5, limit=5
            )
            assert totals == {edge["to_symbol_id"]: count}
            assert not await repo.live_edges_for_path(
                cfg.org, cfg.namespace + "-other", path, "treesitter"
            )


async def test_line_only_writer_and_two_tiers_share_one_site_count(env: Any) -> None:
    from server.code.store.index.rows import build_row
    from server.core.ch import get_client

    repo, cfg, _, _ = env
    scope = (cfg.org, cfg.namespace)
    common = dict(
        org=cfg.org,
        namespace=cfg.namespace,
        from_symbol_id="source",
        to_symbol_id="sink",
        path="src/old.py",
        line=2,
        from_qualified_name="source",
        to_qualified_name="sink",
        indexed_commit="e" * 40,
    )

    async def count() -> int:
        totals = await repo.callee_site_counts(*scope, ["source"], min_confidence=0.5, limit=1)
        return int(totals.get("sink", 0))

    # A writer that predates site ranges omits the column on the wire.
    legacy = build_row("code_edges", **common, tier="scip")
    legacy.pop("site_ranges")
    await get_client().insert("loom.code_edges", [legacy])
    assert await count() == 1
    parser = build_row("code_edges", **common, site_ranges=[(12, 18), (20, 26)])
    await repo.insert_rows("code_edges", [parser])
    assert await count() == 2
    await repo.insert_rows("code_edges", [repo.tombstone_of("code_edges", parser)])
    assert await count() == 1
    await repo.insert_rows("code_edges", [repo.tombstone_of("code_edges", legacy)])
    assert await count() == 0


async def test_grouped_miss_rechecks_each_qualifier_against_a_clean_index(env: Any) -> None:
    from dataclasses import replace

    repo, cfg, work, embedder = env
    path, lib = "src/run.cpp", "src/lib.cpp"
    source = b"void run() { Alpha::invoke(); Beta::invoke(); }\n"
    first = _commit(work, {lib: _LIB, path: source})
    await _index(repo, cfg, embedder, first, [lib, path])
    (miss,) = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, path)
    assert miss["call_text"] == "Alpha::invoke"
    assert len(miss["site_ranges"]) == 2
    head = _commit(work, {lib: b"namespace Alpha {\nvoid invoke() {}\n}\n"})
    await _reconcile(repo, cfg, head)
    clean = replace(cfg, namespace=f"{cfg.namespace}-clean")
    await _index(repo, clean, embedder, head, [lib, path])
    for ns in (clean.namespace, cfg.namespace):
        (missing,) = await repo.live_call_misses_for_path(cfg.org, ns, path)
        assert missing["call_text"] == "Beta::invoke"
        assert missing["site_ranges"] == [(30, 44)]
        (bound,) = [
            e
            for e in await repo.live_edges_for_path(cfg.org, ns, path, "treesitter")
            if e["edge_kind"] == "calls"
        ]
        assert bound["to_qualified_name"] == "Alpha::invoke"
        assert bound["site_ranges"] == [(13, 28)]


async def test_jsx_reference_and_calls_keep_one_stable_row(env: Any) -> None:
    repo, cfg, work, embedder = env
    path = "src/app.tsx"
    source = (
        b"function Label() {return null;}\nfunction App() { Label(); Label(); return <Label/>; }\n"
    )
    head = _commit(work, {path: source})
    versions = []
    for _ in range(2):
        await _index(repo, cfg, embedder, head, [path])
        (bound,) = [
            e
            for e in await repo.live_edges_for_path(cfg.org, cfg.namespace, path, "treesitter")
            if e["edge_kind"] == "calls"
        ]
        assert [source[a:b] for a, b in bound["site_ranges"]] == [b"Label()", b"Label()"]
        versions.append(bound["max_version"])
    assert versions[0] == versions[1]


async def test_many_edges_in_one_path_do_not_hide_another_importer(env: Any) -> None:
    from server.code.store.index.rows import build_row

    repo, cfg, _, _ = env
    scope = cfg.org, cfg.namespace
    rows = [
        build_row(
            "code_edges",
            org=cfg.org,
            namespace=cfg.namespace,
            edge_kind="includes",
            from_symbol_id="file",
            to_symbol_id="lib",
            path="src/first.ts" if i <= 5000 else "src/last.ts",
            line=i,
            indexed_commit="d" * 40,
        )
        for i in range(1, 5002)
    ]
    await repo.insert_rows("code_edges", rows)
    live = await repo.live_edges_to_symbols(*scope, ["lib"], edge_kinds=["includes"])
    assert {row["path"] for row in live} == {"src/first.ts", "src/last.ts"}
    assert len(live) == 2
    await repo.insert_rows("code_edges", [repo.tombstone_of("code_edges", rows[-1])])
    assert (
        await repo.live_edges_to_symbols(
            *scope, ["lib"], edge_kinds=["includes"], after="src/first.ts"
        )
        == []
    )


async def test_an_interrupted_repair_past_the_queue_limit_matches_a_clean_index(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from server.code.app.index import dependents
    from server.code.app.index.pass_budget import git_text_source
    from server.settings import settings

    repo, cfg, work, embedder = env
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 1)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 1)
    monkeypatch.setattr(settings, "code_ingest_dependents_drain_per_pass", 1)
    files = _reexport_files("ts", "a")
    body = files.pop("src/app.ts")
    callers = [f"src/app{i}.ts" for i in range(4)]
    files.update(dict.fromkeys(callers, body))
    first = _commit(work, files)
    with git_text_source(cfg.git_dir, first):
        await _index(repo, cfg, embedder, first, list(files))
    for path in callers:
        await _importer_edges(repo, cfg, path, "a")

    files["src/lib/index.ts"] = _reexport_files("ts", "b")["src/lib/index.ts"]
    head = _commit(work, files)
    clean = replace(cfg, namespace=f"{cfg.namespace}-clean")
    with git_text_source(cfg.git_dir, head):
        await _index(repo, clean, embedder, head, list(files))
    result = await _reconcile(repo, cfg, head)
    assert (result.dependents_reingested, result.dependents_queued) == (1, 1)
    assert await _owes(repo, cfg, head), "the queued path sends the entry to the drain leg"
    assert (await _drain(repo, cfg, head)).dependents_drained == 1

    async def interrupted(*_a: Any, **_kw: Any) -> None:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(dependents, "reextract_paths", interrupted)
        with pytest.raises(_Killed):
            await _drain(repo, cfg, head)
    for _ in range(2):
        assert (await _drain(repo, cfg, head)).dependents_drained == 1
    paths, detail = await dependents.read_pending(repo, cfg.org, cfg.namespace)
    assert paths == [] and not detail["scans"], "no path or lookup left queued"
    assert not await _owes(repo, cfg, head), "the drained entry leaves the drain leg"
    assert (await _drain(repo, cfg, head)).dependents_drained == 0
    for path in callers:
        expected = await _importer_edges(repo, clean, path, "b")
        assert await _importer_edges(repo, cfg, path, "b") == expected


async def test_a_full_closure_read_repairs_the_remaining_callers(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    repo, cfg, work, embedder = env
    callers = [f"src/caller{i}.cpp" for i in range(3)]
    files = {"src/lib.cpp": _LIB} | {path: _caller(i) for i, path in enumerate(callers)}
    first = _commit(work, files)
    await _index(repo, cfg, embedder, first, list(files))
    monkeypatch.setattr(settings, "code_closure_repair_max_sites", 1)

    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})
    result = await _reconcile(repo, cfg, head)
    assert result.closure_resolved == 1
    assert result.dependents_reingested == 2
    helper = await _helper_id(repo, cfg)
    for path in callers:
        (edge,) = await _edges_to(repo, cfg, path, helper)
        assert _text(edge["indexed_commit"]) == head
        assert await _declined(repo, cfg, path) == []
