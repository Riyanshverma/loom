"""A changed file re-resolves the files that name it.

CH-free but for the owed record's versions, read back from clickhouse-local. The derivation of a commit's dependents set, the closure repair of
declined sites, the per-commit cap + pending queue, the edges-only ingest
path and the worker/reconcile wiring are each driven through stub repos.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.code.app.index import dependents as d
from server.code.app.index import ingest, ingest_parse
from server.code.app.index.denylist import Denylist
from server.code.app.index.dependent_pages import Scan, target_batches
from server.code.store.index import CodeRepo
from server.core.ch import sequential_reads_active
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.code_fixtures import repo_config

SHA = "c" * 40


def _miss(
    name: str,
    path: str,
    line: int = 5,
    *,
    call_text: str = "",
    disposition: str = "unresolved",
    frm: str = "from1",
) -> dict[str, Any]:
    return {
        "callee_name": name,
        "path": path,
        "line": line,
        "from_symbol_id": frm,
        "from_qualified_name": f"{path}::caller",
        "call_text": call_text or name,
        "disposition": disposition,
        "candidates": 0,
        "indexed_commit": "a" * 40,
        "created_at": None,
        "max_version": 1,
        "live_tombstoned_at": None,
        "org": "o",
        "namespace": "n",
    }


def _edge(path: str, to: str, conf: float = 0.6, kind: str = "calls") -> dict[str, Any]:
    return {
        "tier": "treesitter",
        "edge_kind": kind,
        "to_symbol_id": to,
        "from_symbol_id": "f",
        "path": path,
        "line": 3,
        "to_qualified_name": "q",
        "confidence": conf,
    }


class _Stats:
    def __init__(self, added=(), removed=(), ids=(), path=""):
        self.path = path
        self.symbol_names_added = list(added)
        self.symbol_names_removed = list(removed)
        self.symbols_tombstoned_ids = list(ids)


# ---- pure derivation --------------------------------------------------------


def test_commit_delta_gathers_names_and_ids_and_tolerates_none() -> None:
    delta = d.CommitDelta.from_stats(
        [_Stats(added=["foo", "", "bar"]), None, _Stats(removed=["baz"], ids=["s1", ""])],
        {"src/a.cpp"},
    )
    assert delta.names_added == {"foo", "bar"} and delta.names_removed == {"baz"}
    assert delta.symbols_tombstoned == {"s1"} and delta.touched_paths == {"src/a.cpp"}
    assert not delta.empty and d.CommitDelta(touched_paths={"x"}).empty


def test_plan_closure_repair_applies_rule_three_exactly() -> None:
    table = {
        "foo": [("idF", "DB::foo", "function")],
        "bar": [("idB1", "A::bar", "function"), ("idB2", "B::bar", "function")],
        "qux": [("idQ1", "X::qux", "function"), ("idQ2", "Y::qux", "function")],
    }
    misses = [
        _miss("foo", "src/1.cpp"),  # one def -> binds
        _miss("bar", "src/2.cpp"),  # two defs -> stays declined
        _miss("qux", "src/3.cpp", call_text="X::qux"),  # qualification pins one
        _miss("foo", "src/4.cpp", disposition="ambiguous"),  # not unresolved: untouched
        _miss("zap", "src/5.cpp"),  # not added this commit
    ]
    resolvable, targets, left = d.plan_closure_repair(misses, table, {"foo", "bar", "qux"})
    assert [(m["path"], t["symbol_id"]) for m, t in zip(resolvable, targets, strict=True)] == [
        ("src/1.cpp", "idF"),
        ("src/3.cpp", "idQ1"),
    ]
    assert left == 1  # bar


def test_derive_dependents_unions_sources_keeps_touched_paths_and_sorts() -> None:
    """A touched path whose own live miss or edge depends on the
    delta is a dependent (same-commit ordering — the caller was derived
    before its definer landed)."""
    delta = d.CommitDelta(touched_paths={"src/t.cpp", "src/i.cpp"})
    paths, by = d.derive_dependents(
        delta,
        miss_paths=["src/z.cpp", "src/t.cpp", "src/a.cpp"],
        tombstoned_edge_paths=["src/m.cpp", "src/a.cpp"],
        binding_paths=["src/app.py", "src/app.py"],
        ambiguous_edge_paths=["src/q.cpp"],
    )
    assert paths == ["src/a.cpp", "src/app.py", "src/m.cpp", "src/q.cpp", "src/t.cpp", "src/z.cpp"]
    assert by == {
        "a_declined_sites": 3,
        "b_tombstoned_targets": 2,
        "c_module_bindings": 1,
        "d_now_ambiguous": 1,
    }
    assert d.split_by_cap(paths, 3) == (paths[:3], paths[3:])
    assert d.split_by_cap(paths, 0) == ([], paths)


# ---- per-commit run against a stub repo --------------------------------------


class _Repo:
    def __init__(self, *, misses=None, table=None, edges_to=None):
        self.misses = misses or []
        self.table = table or {}
        self.edges_to = edges_to or {}
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.state: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.symbols: dict[str, list[dict[str, Any]]] = {}

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        return {p: list(self.symbols.get(p, [])) for p in paths}

    async def live_call_misses_for_names(self, org, ns, names, *, limit=2000):
        self.calls.append(("misses", list(names), limit))
        return [m for m in self.misses if m["callee_name"] in names][:limit]

    async def live_miss_paths_for_names(self, org, ns, names, *, after, limit):
        return sorted(
            {m["path"] for m in self.misses if m["callee_name"] in names and m["path"] > after}
        )[:limit]

    async def name_candidates(self, org, ns, names):
        self.calls.append(("names", list(names)))
        return {n: self.table[n] for n in names if n in self.table}

    async def live_edges_to_symbols(
        self,
        org,
        ns,
        ids,
        *,
        tier="treesitter",
        edge_kinds=None,
        max_confidence=None,
        after="",
        limit=5000,
    ):
        self.calls.append(("edges_to", list(ids), tuple(edge_kinds or ()), max_confidence))
        rows = [
            r
            for i in ids[:1000]
            for r in self.edges_to.get(i, [])
            if (max_confidence is None or r["confidence"] <= max_confidence)
            and (edge_kinds is None or r["edge_kind"] in edge_kinds)
        ]
        paths = sorted({r["path"] for r in rows if r["path"] > after})
        return [{"path": path} for path in paths[:limit]]

    async def insert_rows(self, table, rows):
        self.inserts.append((table, rows))

    async def get_state(self, org, ns, key):
        return self.state.get(key, {}).get("value", "")

    async def chunk_embed_coverage(self, org, ns):
        return 0, 0

    async def all_state(self, org, ns):
        return self.state

    async def get_states(self, org, ns, keys):
        return {key: self.state[key]["value"] for key in keys if key in self.state}

    async def set_state(self, org, ns, key, value, detail=""):
        self.state[key] = {"value": value, "detail": detail}

    rewrite_state = set_state

    def rows(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserts if t == table for r in rows]


def _owed(repo: _Repo) -> dict[str, Any]:
    row = repo.state.get(d.OWED_KEY) or {}
    return dict(json.loads(str(row.get("detail") or "{}")).get("paths") or {})


def _fakes(missing: set[str] | None = None):
    seen: list[tuple[str, dict[str, Any]]] = []

    async def show_file(git_dir, sha, path, max_bytes=0):
        return None if path in (missing or set()) else b"int x;"

    class _S:
        skipped = False
        edges_new, edges_tombstoned, misses_new, misses_tombstoned = 2, 1, 0, 1

    async def ingest_file(repo, org, ns, *, path, source, commit_sha, **kw):
        seen.append((path, kw))
        if path == "src/boom.cpp":
            raise ValueError("parse")
        return _S()

    return seen, show_file, ingest_file


def _run(repo, delta, **over):
    seen, show_file, ingest_file = _fakes(over.pop("missing", None))
    kw = dict(
        delta=delta,
        commit_sha=SHA,
        git_dir="/git",
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model="m",
        dependents_enabled=True,
        closure_enabled=True,
        max_files=200,
        pending_max=5000,
        closure_max_names=500,
        closure_max_sites=2000,
    )
    kw.update(over)
    return asyncio.run(d.run_for_commit(repo, "o", "n", **kw)), seen


def test_disabled_or_empty_delta_does_nothing() -> None:
    repo = _Repo()
    (c, deps), seen = _run(repo, d.CommitDelta(touched_paths={"a"}))
    assert (c, deps, seen, repo.calls) == (None, None, [], [])
    (c, deps), seen = _run(
        repo, d.CommitDelta(names_added={"foo"}), dependents_enabled=False, closure_enabled=False
    )
    assert (c, deps, seen, repo.calls) == (None, None, [], [])


def test_closure_repair_binds_unique_names_and_batches_one_insert_per_table() -> None:
    repo = _Repo(
        misses=[
            _miss("foo", "src/1.cpp", 7),
            _miss("foo", "src/2.cpp", 9),
            _miss("bar", "src/3.cpp"),
        ],
        table={
            "foo": [("idF", "DB::foo", "function")],
            "bar": [("b1", "A::bar", "function"), ("b2", "B::bar", "function")],
        },
    )
    delta = d.CommitDelta(touched_paths={"src/def.cpp"}, names_added={"foo", "bar"})
    (closure, deps), seen = _run(repo, delta)

    assert closure.names == 2 and closure.names_unique == 1 and closure.sites_read == 3
    assert closure.resolved == 2 and closure.left_declined == 1
    edges = repo.rows("code_edges")
    assert [
        (e["path"], e["line"], e["to_symbol_id"], e["confidence"], e["indexed_commit"])
        for e in edges
    ] == [("src/1.cpp", 7, "idF", 0.6, SHA), ("src/2.cpp", 9, "idF", 0.6, SHA)]
    assert all(e["tier"] == "treesitter" and e["edge_kind"] == "calls" for e in edges)
    tombs = repo.rows("code_call_sites_unresolved")
    assert [(t["path"], t["line"]) for t in tombs] == [("src/1.cpp", 7), ("src/2.cpp", 9)]
    assert all(t["tombstoned_at"] is not None and t["callee_name"] == "foo" for t in tombs)
    # exactly one insert per table for the whole commit
    assert [t for t, _ in repo.inserts] == ["code_edges", "code_call_sites_unresolved"]

    # the bound sites are NOT re-extracted; bar's declined site (now
    # ambiguous, count stale) and bar's two now-ambiguous targets are
    assert sorted(p for p, _ in seen) == ["src/3.cpp"]
    assert deps.by_source["a_declined_sites"] == 1 and deps.reingested == 1
    assert all(kw["edges_only"] is True and kw["embedder"] is None for _, kw in seen)
    assert deps.edges_new == 2 and deps.edges_tombstoned == 1 and deps.misses_tombstoned == 1


def test_dependents_follow_tombstoned_targets_and_ambiguous_names() -> None:
    repo = _Repo(
        table={"dup": [("d1", "A::dup", "function"), ("d2", "B::dup", "function")]},
        edges_to={
            "gone": [
                _edge("src/caller.cpp", "gone", 0.6),
                _edge("src/def.cpp", "gone", 1.0),
                _edge("src/kid.cpp", "gone", 0.9, kind="inherits"),
            ],
            "d1": [_edge("src/amb.cpp", "d1", 0.6), _edge("src/local.cpp", "d1", 1.0)],
        },
    )
    delta = d.CommitDelta(
        touched_paths={"src/def.cpp", "src/Common/h.h"},
        names_added={"dup"},
        symbols_tombstoned={"gone"},
    )
    (closure, deps), seen = _run(repo, delta, closure_enabled=False)
    assert closure is None
    # src/def.cpp is touched AND holds a live edge into the id it tombstoned:
    # re-derived in the same commit
    assert deps.by_source == {
        "a_declined_sites": 0,
        "b_tombstoned_targets": 3,
        "c_module_bindings": 0,
        "d_now_ambiguous": 1,
    }
    assert sorted(p for p, _ in seen) == [
        "src/amb.cpp",
        "src/caller.cpp",
        "src/def.cpp",
        "src/kid.cpp",
    ]
    # (b) any grade, every dependent edge kind; (d) only the repo-wide grade
    kinds = {c[2]: c[3] for c in repo.calls if c[0] == "edges_to"}
    assert kinds[("calls", "inherits", "fixture_use", "reads", "uses_type")] is None
    assert kinds[("calls",)] == 0.65
    assert not repo.state, "nothing queued under the cap"


def test_python_type_module_change_repairs_reader_without_symbol_tombstone() -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    provider = "src/pkg/provider.py"
    reader = "src/pkg/reader.py"
    provider_id = file_symbol_id(provider)
    repo = _Repo(edges_to={provider_id: [_edge(reader, provider_id, 1.0, kind="uses_type")]})
    delta = d.CommitDelta(touched_paths={provider})
    (closure, deps), seen = _run(repo, delta, closure_enabled=False)
    assert delta.empty and closure is None and deps.reingested == 1
    assert [path for path, _ in seen] == [reader]


@pytest.mark.parametrize("module", ["pkg/__init__.py", "api.py", "lib/index.ts", "lib/api.mjs"])
def test_changed_imports_repair_existing_callers_with_no_symbol_delta(module: str) -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    ext = "py" if module.endswith(".py") else "ts"
    a, b = f"a.{ext}", f"b.{ext}"
    key = file_symbol_id(module)
    header = file_symbol_id("other.h")
    repo = _Repo(
        edges_to={
            key: [_edge(b, key, 1, "includes"), _edge(a, key, 1, "includes")],
            header: [_edge("other.cpp", header, 1, "includes")],
        }
    )
    delta = d.CommitDelta(touched_paths={module, "other.h"})
    (closure, deps), seen = _run(repo, delta, closure_enabled=False, max_files=1)
    assert delta.empty and closure is None
    assert [path for path, _ in seen] == [a]
    assert deps.candidates == 2 and deps.queued == 1
    assert asyncio.run(d.read_pending(repo, "o", "n"))[0] == [b]
    assert all(opts["edges_only"] and opts["embedder"] is None for _, opts in seen)


def test_a_module_past_the_first_thousand_still_repairs_its_importer() -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    paths = [f"pkg/m{i:04}.ts" for i in range(1001)]
    last = file_symbol_id(paths[-1])
    repo = _Repo(
        edges_to={
            last: [_edge("app.ts", last, 1, "includes")],
            "gone": [_edge("caller.cpp", "gone")],
        }
    )
    delta = d.CommitDelta(touched_paths=set(paths), symbols_tombstoned={"gone"})
    (_, deps), seen = _run(repo, delta, closure_enabled=False)
    assert {path for path, _ in seen} == {"app.ts", "caller.cpp"}
    assert deps.reingested == 2


def test_a_full_page_of_imports_does_not_hide_a_python_type_reader() -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    # The same 100 clients import all 50 modules. Their 5,000 rows sort before the reader.
    modules = {f"lib/m{i}.ts" for i in range(50)}
    clients = {f"app/client{i}.ts" for i in range(100)}
    edges = {
        key: [_edge(client, key, 1, "includes") for client in clients]
        for key in map(file_symbol_id, modules)
    }
    provider = file_symbol_id("a_provider.py")
    edges[provider] = [_edge("zreader.py", provider, 1, "uses_type")]
    delta = d.CommitDelta(touched_paths=modules | {"a_provider.py"})
    (_, deps), seen = _run(_Repo(edges_to=edges), delta, closure_enabled=False)
    assert {path for path, _ in seen} == clients | {"zreader.py"}
    assert deps.reingested == 101


@pytest.mark.asyncio
async def test_a_failed_import_lookup_retries_even_when_the_module_has_no_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.index.pass_commit import _resolve_owed
    from server.code.domain.extract.treesitter import file_symbol_id

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    module = "lib/index.ts"
    key = file_symbol_id(module)
    repo = _Repo(edges_to={key: [_edge("app.ts", key, 1, "includes")]})
    await d.owe(repo, "o", "n", {module: []}, sha=SHA)
    seen, show_file, ingest_file = _fakes()

    async def resolve() -> CodeIngestResult:
        result = CodeIngestResult()
        owed, revision = await d.read_owed_record(repo, "o", "n")
        await _resolve_owed(
            repo,
            "o",
            "n",
            "/g",
            revision,
            owed,
            embedding_model="m",
            gitrepo=SimpleNamespace(show_file=show_file),
            ingest_file=ingest_file,
            denylist=Denylist(),
            result=result,
        )
        return result

    with patch.object(repo, "live_edges_to_symbols", side_effect=ConnectionError("offline")):
        failed = await resolve()
    assert failed.errors and not seen
    assert await d.read_owed_record(repo, "o", "n") == ({module: []}, SHA)
    assert (await resolve()).errors == []
    assert [path for path, _ in seen] == ["app.ts"]
    assert await d.read_owed(repo, "o", "n") == {}


def test_cap_queues_overflow_merges_and_bounds_the_pending_queue() -> None:
    misses = [_miss("foo", f"src/{i:02d}.cpp") for i in range(6)]
    repo = _Repo(misses=misses, table={})
    repo.state[d.PENDING_KEY] = {
        "value": "1",
        "detail": json.dumps({"paths": ["src/zz.cpp"], "dropped_total": 2}),
    }
    delta = d.CommitDelta(touched_paths=set(), names_removed={"foo"})
    (closure, deps), seen = _run(repo, delta, max_files=2, pending_max=4, closure_enabled=False)
    assert [p for p, _ in seen] == ["src/00.cpp", "src/01.cpp"], "deterministic head"
    assert deps.candidates == 6 and deps.reingested == 2
    detail = json.loads(repo.state[d.PENDING_KEY]["detail"])
    assert detail["paths"] == ["src/zz.cpp", "src/02.cpp", "src/03.cpp", "src/04.cpp"]
    assert repo.state[d.PENDING_KEY]["value"] == "4"
    assert deps.queued == 3 and deps.pending_total == 4 and deps.scans == 1
    assert detail["dropped_total"] == 2 and detail["head"] == SHA[:12]
    assert _drain(repo, 4) == detail["paths"]
    assert _drain(repo, 1) == ["src/05.cpp"]
    assert not _drain(repo, 1)


def _drain(repo: _Repo, budget: int) -> list[str]:
    seen, show_file, ingest_file = _fakes()
    asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=budget,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    return [p for p, _ in seen]


def test_large_retirement_and_ambiguity_read_all_target_batches() -> None:
    ids = [f"s{i:04}" for i in range(1001)]
    repo = _Repo(
        edges_to={
            ids[-1]: [_edge("a.cpp", ids[-1])],
            "z": [_edge("b.cpp", "z"), _edge("c.cpp", "z", 1)],
        },
        table={"func": [(key, "func", "function") for key in [*ids[:-1], "z"]]},
    )
    delta = d.CommitDelta(symbols_tombstoned=set(ids), names_added={"func"})
    (_, deps), seen = _run(repo, delta)
    assert [p for p, _ in seen] == ["a.cpp", "b.cpp"]
    assert deps.reingested == 2
    ambiguous = [len(batch) for batch in target_batches([*ids[:-1], "z"])]
    assert [len(c[1]) for c in repo.calls if c[0] == "edges_to"] == [1000, 1, *ambiguous]


def test_large_import_fanout_resumes_from_the_last_durable_path(monkeypatch) -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 5000)
    key = file_symbol_id("lib.ts")
    callers = [f"client{i:04}.ts" for i in range(5002)]
    repo = _Repo(edges_to={key: [_edge(p, key, 1, "includes") for p in callers]})
    delta = d.CommitDelta(touched_paths={"lib.ts"})
    (_, deps), seen = _run(repo, delta, max_files=0)
    assert not seen and (deps.pending_total, deps.scans) == (5000, 1)
    assert not _drain(repo, 0)
    # A worker that only understands the path queue drains the first page.
    repo.state[d.PENDING_KEY] = {"value": "0", "detail": '{"paths":[]}'}
    assert _drain(repo, 1) == [callers[-2]]
    assert _drain(repo, 1) == [callers[-1]]
    assert not _drain(repo, 1)


def test_full_closure_read_revisits_every_declined_path() -> None:
    repo = _Repo(misses=[_miss("func", f"{i}.cpp") for i in range(4)])
    delta = d.CommitDelta(names_removed={"func"})
    (_, deps), seen = _run(repo, delta, closure_max_sites=1, max_files=1, pending_max=1)
    assert [p for p, _ in seen] == ["0.cpp"]
    assert deps.scans == 1
    assert _drain(repo, 1) == ["1.cpp"]
    assert _drain(repo, 2) == ["2.cpp", "3.cpp"]
    assert not _drain(repo, 2)


class _CeilingRepo(_Repo):
    """A store that refuses a reverse read, as ClickHouse's row or byte ceiling does, when
    its targets hold more than `ceiling` rows between them, whatever its filters keep."""

    def __init__(self, ceiling: int, code: int = 158, **kw: Any) -> None:
        super().__init__(**kw)
        self.ceiling, self.code, self.reads = ceiling, code, []

    def _check(self, keys: list[str], rows: int) -> None:
        self.reads.append(len(keys))
        if rows > self.ceiling:
            raise DatabaseError(
                f"Code: {self.code}. DB::Exception: Limit for rows or bytes exceeded, "
                f"max: {self.ceiling}, current: {rows}"
            )

    async def live_edges_to_symbols(self, org, ns, ids, **kw):
        self._check(ids, sum(len(self.edges_to.get(i, [])) for i in ids))
        return await super().live_edges_to_symbols(org, ns, ids, **kw)

    async def live_miss_paths_for_names(self, org, ns, names, *, after, limit):
        self._check(names, sum(m["callee_name"] in names for m in self.misses))
        return await super().live_miss_paths_for_names(org, ns, names, after=after, limit=limit)


@pytest.mark.parametrize("code", [158, 307])
@pytest.mark.parametrize("kind", ["retired", "misses"])
def test_a_read_past_the_ceiling_reads_its_targets_in_halves_to_the_same_page(
    kind: str, code: int
) -> None:
    """Eight targets of three rows each are past a ceiling of five rows: the read splits
    them down to reads of one target, and each page, at every limit and cursor, holds the
    paths and the `more` of the read the ceiling did not refuse."""
    keys = [f"s{i}" for i in range(8)]
    paths = {key: [f"p{(i * 3 + n) % 10}.cpp" for n in range(3)] for i, key in enumerate(keys)}
    edges = {key: [_edge(path, key) for path in paths[key]] for key in keys}
    misses = [_miss(key, path) for key in keys for path in paths[key]]
    whole = _Repo(edges_to=edges, misses=misses)
    capped = _CeilingRepo(5, code, edges_to=edges, misses=misses)
    for after in ("", "p3.cpp"):
        for limit in range(1, 12):
            scan = Scan(kind, tuple(keys), after)
            [want] = asyncio.run(scan.read(whole, "o", "n", limit))
            [got] = asyncio.run(scan.read(capped, "o", "n", limit))
            assert (got.paths, got.more) == (want.paths, want.more), (after, limit)
    assert capped.reads[:7] == [8, 4, 2, 1, 1, 2, 1]


def test_a_target_whose_edges_alone_pass_the_ceiling_stays_owed_until_its_read_fits(
    caplog,
) -> None:
    """A retired target whose own edges are past the ceiling cannot be read in fewer
    targets: the commit's other dependents are repaired and the step completes, and the
    target stays a saved lookup, so graph answers are lower bounds. The drain reads it again
    in turn and repairs its callers once its read fits."""
    import logging

    from server.code.app.symbol.coverage import repair_gap

    hot = [f"hot{i}.cpp" for i in range(5)]
    repo = _CeilingRepo(
        4,
        edges_to={
            "cold": [_edge("a.cpp", "cold")],
            "hot": [_edge(path, "hot") for path in hot],
        },
    )
    delta = d.CommitDelta(symbols_tombstoned={"cold", "hot"})
    with caplog.at_level(logging.WARNING, logger="loom.code_index.dependents"):
        (_, deps), seen = _run(repo, delta)
    assert [p for p, _ in seen] == ["a.cpp"]
    assert (deps.reingested, deps.scans, deps.pending_total) == (1, 1, 0)
    assert repo.reads == [2, 1, 1]
    assert any("retired target hot" in r.getMessage() for r in caplog.records)
    assert json.loads(repo.state[d.DEPENDENTS_SCANS_KEY]["detail"])["scans"] == [
        ["retired", ["hot"], ""]
    ]
    assert asyncio.run(repair_gap(repo, "o", "n")) == "repair_pending"

    assert not _drain(repo, 5), "still past the ceiling: read again, still saved"
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "1"
    repo.ceiling = 5
    assert _drain(repo, 5) == hot
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "0"
    assert asyncio.run(repair_gap(repo, "o", "n")) == ""


def test_a_reverse_read_that_fails_for_another_reason_fails_the_step() -> None:
    """A timeout is no size refusal: it is raised without a split, and the step stays owed,
    as before."""
    repo = _CeilingRepo(
        0, 159, edges_to={"gone": [_edge("a.cpp", "gone")], "old": [_edge("b.cpp", "old")]}
    )
    with pytest.raises(DatabaseError, match="Code: 159"):
        _run(repo, d.CommitDelta(symbols_tombstoned={"gone", "old"}))
    assert repo.reads == [2]


def _saved_scan(repo: _Repo, kind: str, keys: list[str]) -> None:
    detail = {"since": 1, "scans": [[kind, keys, ""]], "resume": None}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "1", "detail": json.dumps(detail)}


def test_the_drain_reads_a_saved_lookup_past_the_ceiling_in_halves() -> None:
    """A saved lookup whose targets' rows are past the ceiling is read by the drain in
    halves, outside the queue's claim, and its paths are queued and repaired."""
    keys = ["s0", "s1", "s2", "s3"]
    repo = _CeilingRepo(5, edges_to={key: [_edge(f"{key}.cpp", key)] * 2 for key in keys})
    _saved_scan(repo, "retired", keys)
    assert _drain(repo, 4) == ["s0.cpp", "s1.cpp", "s2.cpp", "s3.cpp"]
    assert repo.reads == [4, 2, 2]
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "0"


def _staged(repo: _Repo, ingest_file: Any) -> int:
    _, show_file, _ = _fakes()
    drained = d.drain_staged(
        repo,
        "o",
        "n",
        head=SHA,
        git_dir="/g",
        budget=200,
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model="m",
    )
    return asyncio.run(drained)


def test_a_staged_drain_reads_a_lookup_past_the_ceiling_once() -> None:
    """A target whose own edges pass the ceiling gives a page with no paths and stays saved:
    the leg reads it once rather than refusing the same read until its budget is spent."""
    repo = _CeilingRepo(4, edges_to={"hot": [_edge(f"hot{i}.cpp", "hot") for i in range(5)]})
    _saved_scan(repo, "retired", ["hot"])
    _, _, ingest_file = _fakes()
    assert _staged(repo, ingest_file) == 0
    assert repo.reads == [1], "one refused read"
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "1"


def test_a_staged_drain_tries_each_failing_retry_once() -> None:
    """Two retry lookups whose files fail again each go back behind the other: the leg tries
    each once rather than until its budget is spent."""
    tried: list[str] = []

    async def failing(repo, org, ns, *, path, **kw):
        tried.append(path)
        raise ValueError("parse")

    repo = _Repo()
    scans = [["retry", ["src/f.cpp"], ""], ["retry", ["src/g.cpp"], ""]]
    detail = {"since": 1, "scans": scans, "resume": None}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "2", "detail": json.dumps(detail)}
    assert _staged(repo, failing) == 0
    assert tried == ["src/f.cpp", "src/g.cpp"]
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "2"


def test_a_staged_drain_reads_past_a_held_lookup_to_the_next_then_stops() -> None:
    """A lookup past the ceiling goes behind the next one, which is read and repaired; the
    leg then stops at the held lookup instead of reading it again."""
    repo = _CeilingRepo(
        4,
        edges_to={
            "hot": [_edge(f"hot{i}.cpp", "hot") for i in range(5)],
            "cold": [_edge("a.cpp", "cold")],
        },
    )
    scans = [["retired", ["hot"], ""], ["retired", ["cold"], ""]]
    detail = {"since": 1, "scans": scans, "resume": None}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "2", "detail": json.dumps(detail)}
    seen, _, ingest_file = _fakes()
    assert _staged(repo, ingest_file) == 1
    assert [p for p, _ in seen] == ["a.cpp"]
    assert repo.reads == [1, 1], "the held lookup is read once"
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "1"


def test_a_held_lookup_is_read_at_most_once_for_each_lookup_left_in_a_staged_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page smaller than the budget leaves the readable lookup more to read, so it comes
    back behind the held one, which is read again before the leg stops: once for each
    lookup left, never once per path of the budget."""
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 2)  # two-path pages
    repo = _CeilingRepo(
        4,
        edges_to={
            "hot": [_edge(f"hot{i}.cpp", "hot") for i in range(5)],
            "cold": [_edge(f"c{i}.cpp", "cold") for i in range(4)],
        },
    )
    scans = [["retired", ["hot"], ""], ["retired", ["cold"], ""]]
    detail = {"since": 1, "scans": scans, "resume": None}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "2", "detail": json.dumps(detail)}
    seen, _, ingest_file = _fakes()
    assert _staged(repo, ingest_file) == 2
    assert [p for p, _ in seen] == ["c0.cpp", "c1.cpp"]
    assert repo.reads == [1, 1, 1], "hot, the first page of cold, hot again"
    assert repo.state[d.DEPENDENTS_SCANS_KEY]["value"] == "2"


def test_the_drain_publishes_no_page_once_another_writer_moved_the_queue() -> None:
    """The drain reads its page before it takes the queue's claim. A writer that queued
    paths meanwhile keeps them, and the lookup stays saved at its cursor."""

    class _Racing(_CeilingRepo):
        async def live_edges_to_symbols(self, org, ns, ids, **kw):
            rows = await super().live_edges_to_symbols(org, ns, ids, **kw)
            await d.write_pending(self, org, ns, ["other.cpp"], head=SHA)
            return rows

    repo = _Racing(5, edges_to={"gone": [_edge("a.cpp", "gone")]})
    _saved_scan(repo, "retired", ["gone"])
    assert _drain(repo, 1) == ["other.cpp"]
    scans = json.loads(repo.state[d.DEPENDENTS_SCANS_KEY]["detail"])["scans"]
    assert scans == [["retired", ["gone"], ""]]


def test_the_drain_publishes_no_page_once_another_writer_moved_its_lookup() -> None:
    """A writer that moves the first lookup's cursor while the drain reads it keeps its
    cursor, and the drain queues nothing from its stale page."""

    class _Racing(_CeilingRepo):
        async def live_edges_to_symbols(self, org, ns, ids, **kw):
            rows = await super().live_edges_to_symbols(org, ns, ids, **kw)
            moved = d.Scan("retired", ("gone",), "a.cpp")
            await d._write_scans(self, org, ns, [moved], 1, None)
            return rows

    repo = _Racing(5, edges_to={"gone": [_edge("a.cpp", "gone"), _edge("b.cpp", "gone")]})
    _saved_scan(repo, "retired", ["gone"])
    assert not _drain(repo, 1)
    assert d.PENDING_KEY not in repo.state
    scans = json.loads(repo.state[d.DEPENDENTS_SCANS_KEY]["detail"])["scans"]
    assert scans == [["retired", ["gone"], "a.cpp"]]


def test_a_lookup_the_ceiling_splits_keeps_one_cursor_per_target_set(monkeypatch) -> None:
    """A drain that reads a lookup whose refused target it saves apart may save the rest
    under targets another cursor already holds. One cursor stays, the one furthest back,
    where the first stood, so no path between the two is skipped."""
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 2)
    x = [_edge(f"x{i:02}.cpp", "x") for i in range(10)]
    repo = _CeilingRepo(10, edges_to={"x": x, "h": [_edge("h.cpp", "h")] * 11})
    detail = {
        "since": 1,
        "scans": [["retired", ["h", "x"], ""], ["retired", ["x"], "x05.cpp"]],
        "resume": None,
    }
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "2", "detail": json.dumps(detail)}
    assert _drain(repo, 2) == ["x00.cpp", "x01.cpp"]
    scans = json.loads(repo.state[d.DEPENDENTS_SCANS_KEY]["detail"])["scans"]
    assert scans == [["retired", ["x"], "x01.cpp"], ["retired", ["h"], ""]]


def test_reextract_skips_missing_paths_and_counts_failures() -> None:
    repo = _Repo()
    seen, show_file, ingest_file = _fakes(missing={"src/gone.cpp"})
    res = asyncio.run(
        d.reextract_paths(
            repo,
            "o",
            "n",
            ["src/a.cpp", "src/gone.cpp", "src/boom.cpp"],
            commit_sha=SHA,
            git_dir="/g",
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert (res.reingested, res.skipped, res.errors) == (1, 1, 1)


def test_drain_pending_respects_budget_and_writes_the_rest_back() -> None:
    repo = _Repo()
    repo.state[d.PENDING_KEY] = {
        "value": "3",
        "detail": json.dumps(
            {"paths": ["src/a.cpp", "src/b.cpp", "src/c.cpp"], "dropped_total": 1}
        ),
    }
    seen, show_file, ingest_file = _fakes()
    res = asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=2,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert [p for p, _ in seen] == ["src/a.cpp", "src/b.cpp"]
    assert (res.files, res.remaining) == (2, 1)
    detail = json.loads(repo.state[d.PENDING_KEY]["detail"])
    assert detail["paths"] == ["src/c.cpp"] and detail["dropped_total"] == 1

    res0 = asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=0,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert res0.files == 0 and res0.remaining == 1


def test_reader_repairs_defer_ready_work_at_the_pass_budget(monkeypatch) -> None:
    import time

    started: list[str] = []
    now = 0.0
    monkeypatch.setattr(d, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    monkeypatch.setattr(settings, "code_ingest_dependents_concurrency", 1)
    _, show_file, _ = _fakes()

    async def ingest_file(*_args, path, **_kwargs):
        nonlocal now
        started.append(path)
        now += 1
        return SimpleNamespace()

    result = asyncio.run(
        d.reextract_paths(
            _Repo(),
            "o",
            "n",
            ["a.py", "b.py", "c.py"],
            commit_sha=SHA,
            git_dir="/g",
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
            stop_after=0.5,
        )
    )
    assert started == ["a.py"]
    assert result.reingested == 1 and result.retry_paths == ["b.py", "c.py"]


def test_pending_repairs_keep_policy_and_retry_transient_errors() -> None:
    repo = _Repo()
    path = "contrib/pkg/reader.py"
    rules = Denylist(builtin=True, include_contrib=True)
    _, show_file, _ = _fakes()
    seen: list[str] = []

    async def load_rules():
        return rules

    async def ingest_file(*_args, path, denylist, **_kwargs):
        assert denylist is rules and not rules.refusal(path, b"x = 1")
        seen.append(path)
        if len(seen) == 1:
            raise ConnectionError("transient write failure")
        return SimpleNamespace()

    async def replay():
        await d.write_pending(repo, "o", "n", [path], head=SHA)
        options = dict(
            head=SHA,
            git_dir="/g",
            budget=1,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
            load_rules=load_rules,
        )
        first = await d.drain_pending(repo, "o", "n", **options)
        assert first.errors == 1 and first.remaining == 1
        second = await d.drain_pending(repo, "o", "n", **options)
        assert second.files == 1 and not second.remaining

    asyncio.run(replay())
    assert seen == [path, path]


# ---- ingest_file(edges_only=True) ------------------------------------------------


class _IngestRepo:
    def __init__(self, existing_edges=None, table=None):
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.reads: list[str] = []
        self.existing_edges = existing_edges or []
        self.table = table or {}

    async def live_chunk_index_for_path(self, *_):
        self.reads.append("chunks")
        return []

    async def chunks_full_by_ids(self, *_):
        return []

    async def live_symbols_for_path(self, *_):
        self.reads.append("symbols")
        return []

    async def live_edges_for_path(self, *_):
        self.reads.append("edges")
        return list(self.existing_edges)

    async def live_call_misses_for_path(self, *_):
        self.reads.append("misses")
        return []

    async def live_registrations_for_path(self, *_):
        return []

    async def name_candidates(self, org, ns, names):
        return {n: self.table[n] for n in names if n in self.table}

    async def insert_rows(self, table, rows):
        self.inserts.append((table, rows))


_SRC = b"int f() { return 1; }\nint g() { return f() + h(); }\n"


class _GuardsRepo(_IngestRepo):
    """`_IngestRepo` with the caller-guard read, so the guard stage runs to its end."""

    async def live_call_guards_for_path(self, *_):
        return []


def _wide_cpp(funcs: int) -> bytes:
    """`funcs` guarded calls to one in-file target: a parse big enough that its walks
    are worth keeping off the loop."""
    out = [b"int target() { return 1; }\n"]
    for i in range(funcs):
        out.append(b"int f%d(int a) {\n  if (a) { return target(); }\n  return 0;\n}\n" % i)
    return b"".join(out)


def _nested_c_source(depth: int) -> bytes:
    """`depth` nested `if` blocks around one call: a parse whose tree nests deeper
    than the default recursion limit, as a generated table's initializer does."""
    return (
        b"int target() { return 1; }\nint caller() {\n"
        + b"if (a) {\n" * depth
        + b"return target();\n"
        + b"}\n" * depth
        + b"}\n"
    )


@pytest.mark.asyncio
async def test_edges_only_touches_edges_and_misses_but_never_chunks_symbols_or_the_file_row() -> (
    None
):
    repo = _IngestRepo(table={"h": [("idH", "DB::h", "function")]})
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_only and not stats.skipped
    assert set(repo.reads) == {"edges", "misses"}
    assert sorted(t for t, _ in repo.inserts) == ["code_call_sites_unresolved", "code_edges"]
    edges = [r for t, rows in repo.inserts if t == "code_edges" for r in rows]
    assert {(e["to_qualified_name"], e["confidence"]) for e in edges} == {
        ("f", 1.0),
        ("DB::h", 0.6),
    }
    assert stats.edges_new == 2 and stats.misses_new == 0


@pytest.mark.asyncio
async def test_edges_only_keeps_unchanged_edges_and_retires_the_stale_miss() -> None:
    """The dependents case itself: the site for `h` was declined at the last
    full ingest; `h` now has one definition. Re-extraction adds the edge and
    tombstones nothing else — `f`'s edge already exists under the same key."""
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    existing = [
        {
            "tier": "treesitter",
            "edge_kind": "calls",
            "from_symbol_id": ids["g"],
            "to_symbol_id": ids["f"],
            "path": "src/a.cpp",
            "line": 2,
            "from_qualified_name": "g",
            "to_qualified_name": "f",
            "confidence": 1.0,
            "site_ranges": [(_SRC.rindex(b"f()"), _SRC.rindex(b"f()") + 3)],
            "indexed_commit": "a" * 40,
            "created_at": None,
        }
    ]
    repo = _IngestRepo(existing_edges=existing, table={"h": [("idH", "DB::h", "function")]})

    async def misses(*_):
        return [_miss("h", "src/a.cpp", 2, frm=ids["g"])]

    repo.live_call_misses_for_path = misses  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_new == 1 and stats.edges_tombstoned == 0
    assert stats.misses_new == 0 and stats.misses_tombstoned == 1
    new_edge = [r for t, rows in repo.inserts if t == "code_edges" for r in rows]
    assert [(e["to_symbol_id"], e["confidence"], e["indexed_commit"]) for e in new_edge] == [
        ("idH", 0.6, SHA)
    ]


@pytest.mark.asyncio
async def test_edges_only_refreshes_a_stale_verdict_under_the_same_site_key() -> None:
    """The site key is (callee, path, line, from); the
    verdict is not part of it. `h` was declined `unresolved` when it had no
    definition; two definitions appeared elsewhere, so the site is now
    `ambiguous` with 2 candidates. Re-extraction must rewrite the row (same
    key, newer version — no tombstone, no new key), and an unchanged verdict
    must write nothing."""
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    two = {"h": [("idH1", "A::h", "function"), ("idH2", "B::h", "function")]}
    existing = [
        {
            "tier": "treesitter",
            "edge_kind": "calls",
            "from_symbol_id": ids["g"],
            "to_symbol_id": ids["f"],
            "path": "src/a.cpp",
            "line": 2,
            "from_qualified_name": "g",
            "to_qualified_name": "f",
            "confidence": 1.0,
            "site_ranges": [(_SRC.rindex(b"f()"), _SRC.rindex(b"f()") + 3)],
            "indexed_commit": "a" * 40,
            "created_at": None,
        }
    ]
    repo = _IngestRepo(existing_edges=existing, table=two)
    stale = _miss("h", "src/a.cpp", 2, frm=ids["g"])  # disposition unresolved, candidates 0

    async def misses(*_):
        return [dict(stale)]

    repo.live_call_misses_for_path = misses  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_new == 0 and stats.edges_tombstoned == 0
    assert stats.misses_new == 0 and stats.misses_tombstoned == 0
    assert stats.misses_refreshed == 1
    rows = [r for t, rows in repo.inserts if t == "code_call_sites_unresolved" for r in rows]
    assert len(rows) == 1
    (row,) = rows
    assert (row["callee_name"], row["path"], row["line"], row["from_symbol_id"]) == (
        "h",
        "src/a.cpp",
        2,
        ids["g"],
    )
    assert row["disposition"] == "ambiguous" and row["candidates"] == 2
    assert row["indexed_commit"] == SHA and row["tombstoned_at"] is None
    assert row["version"] > stale["max_version"]

    # same verdict as stored -> nothing written for the site
    repo2 = _IngestRepo(existing_edges=existing, table=two)
    current = dict(
        stale,
        disposition="ambiguous",
        candidates=2,
        call_text="h",
        site_ranges=[(_SRC.index(b"h()"), _SRC.index(b"h()") + 3)],
    )

    async def misses2(*_):
        return [current]

    repo2.live_call_misses_for_path = misses2  # type: ignore[method-assign]
    stats2 = await ingest.ingest_file(
        repo2,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats2.misses_refreshed == 0 and stats2.misses_new == 0
    assert [r for t, rows in repo2.inserts if t == "code_call_sites_unresolved" for r in rows] == []


@pytest.mark.asyncio
async def test_edges_only_writes_nothing_when_the_parse_degrades(monkeypatch) -> None:
    def _boom(path, source):
        raise RuntimeError("grammar exploded")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", _boom)
    repo = _IngestRepo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.skipped and repo.inserts == [] and repo.reads == []


@pytest.mark.asyncio
async def test_the_guard_walk_of_a_re_extraction_leaves_the_loop_running() -> None:
    """The guard derivation walks the whole parse, so it is a large file's CPU share of
    the re-extraction. The walk runs in a worker thread: it holds for a task on the
    loop, which a loop-bound walk keeps waiting out."""
    from server.code.domain.extract import call_guards

    real = call_guards.extract_call_guards
    ticked = threading.Event()
    seen: dict[str, Any] = {}
    loop = asyncio.get_running_loop()

    def _walk(pf, edges):
        seen["thread"] = threading.current_thread()
        # A callback the loop has to run before the walk may return: a walk on the
        # loop thread never lets it run, so it waits out the timeout instead.
        loop.call_soon_threadsafe(ticked.set)
        seen["loop_ran"] = ticked.wait(5)
        return real(pf, edges)

    repo = _GuardsRepo()
    with patch.object(call_guards, "extract_call_guards", _walk):
        stats = await ingest.ingest_file(
            repo,
            "o",
            "n",
            path="src/w.cpp",
            source=_wide_cpp(300),
            commit_sha=SHA,
            embedding_model="m",
            embedder=None,
            edges_only=True,
        )
    assert seen["loop_ran"], "the guard walk held the event loop"
    assert seen["thread"] is not threading.main_thread()
    assert stats.edges_new == 300


@pytest.mark.asyncio
async def test_the_guard_walk_retries_past_the_default_limit_in_its_own_thread() -> None:
    """A generated table's tree nests past the default recursion limit. The retry
    under the deeper limit reaches the worker too — the limit is the interpreter's —
    so the walk returns guard rows instead of the stage swallowing a RecursionError."""
    import sys

    from server.code.app.index import ingest_reconcile
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.edges_treesitter import Edge
    from server.code.domain.extract.treesitter import parse_cpp

    depth = sys.getrecursionlimit() + 200
    pf = parse_cpp("src/n.c", _nested_c_source(depth))
    caller = next(s.id for s in pf.symbols if s.name == "caller")
    edges = [
        Edge(
            edge_kind="calls",
            from_symbol_id=caller,
            to_symbol_id="idT",
            path="src/n.c",
            line=depth + 3,
            from_qualified_name="caller",
            to_qualified_name="target",
            confidence=1.0,
        )
    ]
    repo = _GuardsRepo()
    await ingest_reconcile._maybe_write_call_guards(
        repo, "o", "n", pf, "src/n.c", SHA, edges, FileIngestStats(path="src/n.c")
    )
    rows = [r for t, rows in repo.inserts if t == "code_caller_guards" for r in rows]
    assert [(r["sites"], r["guards"]) for r in rows] == [([depth + 3], ["a"])]


@pytest.mark.asyncio
async def test_full_ingest_reports_added_and_removed_names() -> None:
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    repo = _IngestRepo()

    async def symbols(*_):
        return [
            {
                "qualified_name": "old",
                "symbol_id": "idOld",
                "name": "old",
                "kind": "function",
                "start_line": 1,
                "end_line": 1,
                "signature": "",
                "path": "src/a.cpp",
                "tier": "treesitter",
                "created_at": None,
            }
        ]

    repo.live_symbols_for_path = symbols  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
    )
    assert sorted(stats.symbol_names_added) == ["f", "g"]
    assert stats.symbol_names_removed == ["old"] and stats.symbols_tombstoned_ids == ["idOld"]
    assert ids["f"] != "idOld"


@pytest.mark.asyncio
async def test_tombstone_file_returns_what_it_retired() -> None:
    class _R(_IngestRepo):
        async def live_chunks_for_path(self, *a, **k):
            return []

        async def live_symbols_for_path(self, *_):
            return [
                {
                    "qualified_name": "DB::f",
                    "symbol_id": "idF",
                    "name": "f",
                    "kind": "function",
                    "path": "src/a.cpp",
                    "created_at": None,
                },
                {
                    "qualified_name": "DB::g",
                    "symbol_id": "idG",
                    "name": "",
                    "kind": "function",
                    "path": "src/a.cpp",
                    "created_at": None,
                },
            ]

        async def live_contracts_for_path(self, *_):
            return []

        async def live_files_for_path(self, *_):
            return []

    stats = await ingest.tombstone_file(_R(), "o", "n", path="src/a.cpp", embedding_model="m")
    assert stats.symbol_names_removed == ["f", "g"], "bare name falls back to the qualified tail"
    assert stats.symbols_tombstoned_ids == ["idF", "idG"] and stats.symbols_tombstoned == 2


# ---- worker + reconcile wiring -------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_skips_dependents_when_both_settings_are_off(monkeypatch) -> None:
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    result = ingest_budget.CodeIngestResult()
    called = []

    async def boom(*a, **k):
        called.append(1)

    with patch("server.code.app.index.dependents.run_for_commit", new=boom):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"])],
            set(),
            embedding_model="m",
            gitrepo=object(),
            ingest_file=object(),
            denylist=Denylist(),
            result=result,
        )
    assert called == [] and result.errors == []


@pytest.mark.asyncio
async def test_worker_counts_dependents_and_records_failures(monkeypatch) -> None:
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 7)
    result = ingest_budget.CodeIngestResult()
    rules = Denylist(builtin=True, include_contrib=True)
    got: dict[str, Any] = {}

    async def fake_run(repo, org, ns, **kw):
        got.update(kw)
        return (
            d.ClosureRepairResult(resolved=3, ms=4),
            d.DependentsResult(candidates=9, reingested=7, queued=2, edges_new=5, ms=11),
        )

    class _Git:
        show_file = object()

    with patch("server.code.app.index.dependents.run_for_commit", new=fake_run):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"]), None],
            {"src/t.cpp"},
            embedding_model="m",
            gitrepo=_Git,
            ingest_file=object(),
            denylist=rules,
            result=result,
        )
    assert got["max_files"] == 7 and got["delta"].names_added == {"x"}
    assert got["denylist"] is rules
    assert got["delta"].touched_paths == {"src/t.cpp"} and got["show_file"] is _Git.show_file
    assert (
        result.closure_resolved,
        result.dependents_reingested,
        result.dependents_queued,
        result.edges_new,
    ) == (3, 7, 2, 5)
    assert result.dependents_ms == 11 and result.closure_ms == 4 and result.errors == []

    async def fail(*a, **k):
        raise RuntimeError("ch down")

    with patch("server.code.app.index.dependents.run_for_commit", new=fail):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"])],
            set(),
            embedding_model="m",
            gitrepo=_Git,
            ingest_file=object(),
            denylist=rules,
            result=result,
        )
    assert result.errors == [f"{SHA[:12]} dependents: RuntimeError: ch down"]


@pytest.mark.asyncio
async def test_a_commit_records_each_round_before_it_writes_and_the_step_runs_from_it(
    monkeypatch,
) -> None:
    """Each round's paths are recorded (`dependents.OWED_KEY`) before the round writes
    them, the step's delta is what the rows say changed since, and the record is cleared
    only once the step has run: a failed step keeps it for the next step or reconcile."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit
    from server.code.app.index import round_reads

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    repo = _Repo()
    repo.symbols = {"src/a.cpp": [{"name": "kept", "symbol_id": "idK"}]}
    seen: list[tuple[str, dict[str, Any]]] = []

    class _Reads:
        hits = misses = 0

        def __init__(self, *a: Any, **k: Any) -> None:
            return None

        async def prefetch(self, *a: Any, **k: Any) -> None:
            return None

        async def flush(self) -> None:
            return None

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    async def write_round(reads, org, ns, sha, round_entries, sources, **kw) -> None:
        for e in round_entries:
            seen.append((e.path, _owed(repo)))  # what the record held when the write began
            if e.path == "src/a.cpp":
                repo.symbols[e.path] = [
                    {"name": "kept", "symbol_id": "idK"},
                    {"name": "added", "symbol_id": "idA"},
                ]
            kw["changed_paths"].append(e.path)

    class _Git:
        @staticmethod
        async def show_file(git_dir, sha, path, max_bytes=0):
            return b"int x;"

    monkeypatch.setattr(round_reads, "RoundReads", _Reads)
    monkeypatch.setattr(ingest_commit, "_prefetch_round_models", nothing)
    monkeypatch.setattr(ingest_commit, "_ingest_round_files", write_round)
    entries = [SimpleNamespace(path=p, status="M") for p in ("src/a.cpp", "src/b.cpp")]
    result = ingest_budget.CodeIngestResult()
    owed: dict[str, Any] = {}
    await ingest_commit._ingest_commit_files(
        repo,
        "o",
        "n",
        "/g",
        SHA,
        entries,
        embedder=None,
        llm=None,
        describe=False,
        embed_reuse_from="",
        denylist=Denylist(),
        result=result,
        gitrepo=_Git,
        ingest_file=object(),
        tombstone_file=object(),
        owed=owed,
    )
    assert seen == [
        ("src/a.cpp", {"src/a.cpp": [["kept", "idK"]]}),
        ("src/b.cpp", {"src/a.cpp": [["kept", "idK"]], "src/b.cpp": []}),
    ]

    async def fail(*a, **k):
        raise RuntimeError("ch down")

    step = {
        "embedding_model": "m",
        "gitrepo": _Git,
        "ingest_file": object(),
        "denylist": Denylist(),
        "result": result,
    }
    with patch("server.code.app.index.dependents.run_for_commit", new=fail):
        await ingest_commit._resolve_owed(repo, "o", "n", "/g", SHA, owed, **step)
    assert result.errors == [f"{SHA[:12]} dependents: RuntimeError: ch down"]
    assert _owed(repo) == owed, "the failed step keeps the record"

    got: dict[str, Any] = {}

    async def fake_run(repo, org, ns, **kw):
        got.update(kw)
        return None, None

    with patch("server.code.app.index.dependents.run_for_commit", new=fake_run):
        await ingest_commit._resolve_owed(repo, "o", "n", "/g", SHA, owed, **step)
    assert got["delta"].names_added == {"added"} and got["delta"].names_removed == set()
    assert got["delta"].touched_paths == {"src/a.cpp", "src/b.cpp"}
    assert _owed(repo) == {}, "cleared once the step has run"


@pytest.mark.asyncio
async def test_reconcile_heals_with_the_whole_heal_batch_and_leaves_the_queue_to_the_drain_leg(
    monkeypatch,
) -> None:
    """The drain leg takes the queued dependents before the walk on every pass, so the
    reconcile drains nothing and its heal takes the whole heal batch, whatever the drain's
    own budget."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 3600)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_drain_per_pass", 2)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    repo = _Repo()
    await d.write_pending(repo, "o", "n", ["src/queued.cpp"], head=SHA)
    result = ingest_budget.CodeIngestResult()

    class _Found:
        stale = [f"src/{i}.cpp" for i in range(6)]
        stale_count, paths_total, commits_distinct, commits_checked = 6, 10, 3, 3
        commits_failed, truncated, took_ms = 0, False, 12
        missing: dict[str, str] = {}

    class _Healed:
        files, chunks_moved, symbols_moved, errors = 2, 0, 0, 0

    healed_paths: list[str] = []

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo_, cfg, head, paths, **k):
        healed_paths.extend(paths)
        return _Healed()

    async def drain(*a, **k):
        raise AssertionError("the reconcile drains nothing")

    class _Emb:
        model_name = "m"

    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.dependents.drain_pending", new=drain),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(repo, _Cfg(), SHA, result)
    assert healed_paths == [f"src/{i}.cpp" for i in range(5)], "the heal gets all 5"
    assert result.dependents_drained == 0 and result.errors == []
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert "dependents_drained" not in detail and "dependents_pending" not in detail
    assert (await d.read_pending(repo, "o", "n"))[0] == ["src/queued.cpp"]


@pytest.mark.asyncio
async def test_reconcile_retries_an_owed_record_and_leaves_the_queue_to_the_drain_leg(
    monkeypatch,
) -> None:
    """The owed branch runs on every pass while the record stays: it retries the record and
    drains nothing, or one entry's drain inside the walk would take every pass."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    repo = _Repo()
    await d.owe(repo, "o", "n", {"src/a.cpp": [["a", "id-a"]]}, sha=SHA)
    retried: list[tuple[str, list[str]]] = []

    async def retry(_repo, _cfg, revision, owed, result, budget):
        retried.append((revision, sorted(owed)))

    async def drain(*a, **k):
        raise AssertionError("the owed branch drains nothing")

    monkeypatch.setattr(w, "_retry_owed", retry)
    result = ingest_budget.CodeIngestResult()
    with patch("server.code.app.index.dependents.drain_pending", new=drain):
        await w._maybe_reconcile(repo, cfg, "b" * 40, result)
    assert retried == [(SHA, ["src/a.cpp"])] and result.errors == []
    assert "reconcile" not in repo.state, "the run is not stamped: the next pass retries"


@pytest.mark.asyncio
async def test_reconcile_resolves_the_names_its_heal_backfill_and_tombstones_changed(
    monkeypatch,
) -> None:
    """The reconcile changes the name table at the head as a commit does: the files it
    healed, backfilled and tombstoned make one delta, read from their symbol rows
    against the record taken before each write, resolved under the per-commit caps,
    its overflow counted in the reconcile's queue size; the record is cleared after."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import HealResult

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 7)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 11)
    monkeypatch.setattr(settings, "code_closure_repair_max_names", 9)
    monkeypatch.setattr(settings, "code_closure_repair_max_sites", 13)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    def _file(path: str, **names: Any) -> Any:
        stats = _Stats(**names)
        stats.path = path  # type: ignore[attr-defined]
        return stats

    class _Found:
        stale = ["src/a.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 1, 3, 0, 0
        commits_failed, truncated, took_ms = 0, False, 1
        missing = {"src/new.cpp": "b1"}
        gone = ["src/old.cpp"]

    async def find(*a, **k):
        return _Found()

    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "kept", "symbol_id": "idK"}],
        "src/old.cpp": [{"name": "gone_fn", "symbol_id": "idG"}],
    }
    owed_before: list[dict[str, Any]] = []

    async def do_heal(repo_, cfg, head, paths, **k):
        if k.get("before_write") is not None:
            await k["before_write"](paths)  # the backfill's round, before its rows
        owed_before.append(_owed(repo_))
        assert d.owed_revision(repo_.state) == head
        for p in paths:
            repo_.symbols[p] = [
                *repo_.symbols.get(p, []),
                {"name": f"from_{p[4:-4]}", "symbol_id": f"id_{p}"},
            ]
        return HealResult(files=len(paths), attempted=len(paths))

    async def tombstone(repo_, org, ns, *, path, embedding_model):
        repo_.symbols.pop(path, None)
        return _file(path, removed=["gone_fn"], ids=["idG"])

    got: dict[str, Any] = {}

    async def fake_run(repo_, org, ns, **kw):
        got.update(kw)
        return (
            d.ClosureRepairResult(resolved=1),
            d.DependentsResult(
                candidates=3, reingested=2, queued=1, enqueued=True, pending_total=4
            ),
        )

    class _Emb:
        model_name = "m"

    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.ingest.tombstone_file", new=tombstone),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(repo, _Cfg(), SHA, result)

    assert owed_before[0] == {"src/a.cpp": [["kept", "idK"]]}, "recorded before the heal"
    assert owed_before[1] == {"src/a.cpp": [["kept", "idK"]], "src/new.cpp": []}
    delta = got["delta"]
    assert delta.touched_paths == {"src/a.cpp", "src/new.cpp", "src/old.cpp"}
    assert delta.names_added == {"from_a", "from_new"} and delta.names_removed == {"gone_fn"}
    assert delta.symbols_tombstoned == {"idG"} and got["commit_sha"] == SHA
    assert (
        got["max_files"],
        got["pending_max"],
        got["closure_max_names"],
        got["closure_max_sites"],
    ) == (7, 11, 9, 13), "the per-commit caps"
    assert got["embedding_model"] == "m" and got["stop_after"] is None
    assert (result.closure_resolved, result.dependents_reingested, result.dependents_queued) == (
        1,
        2,
        1,
    )
    assert result.errors == []
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["gone_tombstoned"] == 1 and detail["dependents_pending"] == 4
    assert _owed(repo) == {}, "the step ran: nothing is owed"


@pytest.mark.asyncio
async def test_a_reconcile_that_changed_no_name_resolves_nothing(monkeypatch) -> None:
    """A healed file whose names stayed put reads nothing more."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import HealResult

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)

    class _Found:
        stale = ["src/a.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 1, 1, 0, 0
        commits_failed, truncated, took_ms = 0, False, 1
        missing: dict[str, str] = {}
        gone: list[str] = []

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo_, cfg, head, paths, **k):
        out = HealResult(files=1, attempted=1)
        out.file_stats = [_Stats()]
        return out

    called: list[int] = []

    async def fake_run(*a, **k):
        called.append(1)

    class _Emb:
        model_name = "m"

    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(_Repo(), cfg, SHA, result)
    assert called == [] and result.errors == []


@pytest.mark.asyncio
async def test_a_dependents_step_that_fails_before_it_runs_is_recorded_and_keeps_the_record(
    monkeypatch, caplog
) -> None:
    """A step that fails before it reaches `run_for_commit` (the denylist read raising)
    is recorded and logged like a step that fails inside it, and the record stays for
    the next reconcile to run the step again."""
    import logging

    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import resolve_owed_dependents

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "kept", "symbol_id": "idK"}, {"name": "added", "symbol_id": "idA"}]
    }
    owed = {"src/a.cpp": [["kept", "idK"]]}
    await d.owe(repo, "o", "n", owed)

    async def denylist_fails(*a: Any, **k: Any) -> Any:
        raise OSError("denylist read")

    ran: list[int] = []

    async def fake_run(*a: Any, **k: Any) -> Any:
        ran.append(1)

    class _Emb:
        model_name = "m"

    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.denylist.load_denylist", new=denylist_fails),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
        caplog.at_level(logging.WARNING, logger="loom.code_index.reconcile"),
    ):
        got = await resolve_owed_dependents(repo, cfg, SHA, owed, result=result)

    assert got is None and ran == []
    assert _owed(repo) == owed, "the record stays for the next reconcile"
    assert result.errors == [f"{SHA[:12]} dependents: OSError"], (
        "the error's kind is kept, its text only logged"
    )
    assert any("denylist read" in r.getMessage() for r in caplog.records), "logged"


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["enqueue", "drain"])
async def test_a_queue_write_keeps_a_record_made_while_it_ran(writer: str) -> None:
    """The queue's writers read the queue, re-extract or merge, and write it back whole.
    A heal that records its files in that window (`loom code reconcile --heal` beside
    the worker, or a reconcile past a stale lease) keeps its record: the queue write
    carries no copy of it to put back."""
    repo = _Repo()
    repo.state[d.PENDING_KEY] = {
        "value": "1",
        "detail": json.dumps({"paths": ["src/q.cpp"], "dropped_total": 0}),
    }
    owed = {"src/h.cpp": [["helper", "idH"]]}
    read = repo.all_state
    first = True

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        nonlocal first
        state: dict[str, Any] = json.loads(json.dumps(await read(org, ns)))
        if first:
            first = False
            await d.owe(repo, org, ns, owed)  # the heal records after the writer's read
        return state

    repo.all_state = all_state  # type: ignore[method-assign]
    if writer == "enqueue":
        await d.enqueue_pending(
            repo, "o", "n", ["src/r.cpp"], head=SHA, touched=[], pending_max=10, pages=[]
        )
    else:
        _seen, show_file, ingest_file = _fakes()
        await d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=1,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    assert _owed(repo) == owed, "the record made while the queue was written stays"


@pytest.mark.asyncio
async def test_two_heals_recording_at_once_keep_each_others_paths() -> None:
    """Each writer of the record rewrites it from what it read. Two heals of different
    paths that record at once, such as `loom code reconcile --heal` beside the worker's
    reconcile, take the record's claim in turn, so neither drops the other's path."""
    repo = _Repo()
    read = repo.all_state

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(json.dumps(await read(org, ns)))
        for _ in range(3):
            await asyncio.sleep(0)  # the other heal runs here
        return state

    repo.all_state = all_state  # type: ignore[method-assign]
    await asyncio.gather(
        d.owe(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]}),
        d.owe(repo, "o", "n", {"src/b.cpp": [["fb", "idB"]]}),
    )
    assert _owed(repo) == {"src/a.cpp": [["fa", "idA"]], "src/b.cpp": [["fb", "idB"]]}


@pytest.mark.asyncio
async def test_the_record_is_read_with_sequential_consistency_under_the_claim() -> None:
    """The holder rebuilds the record from the row the previous holder wrote, which
    another replica may not have yet, so both writers read it with `own_write_reads`."""
    repo = _Repo()
    read = repo.all_state
    seen: list[bool] = []

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        seen.append(sequential_reads_active())
        return await read(org, ns)

    repo.all_state = all_state  # type: ignore[method-assign]
    await d.owe(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]})
    await d.settle_owed(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]})
    assert seen == [True, True]


@pytest.mark.asyncio
async def test_two_reconciles_past_a_stale_lease_keep_each_others_record(monkeypatch) -> None:
    """Two reconciles of one namespace overlap only past a stale lease. The one that
    records second keeps the first one's paths, and the one that clears drops only
    the paths it resolved. On a path both record, the older record stays: B records
    s.cpp and writes it, then A finds it stale and records it after B's write, and
    A's clear leaves B's record for B."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import owe_dependents, resolve_owed_dependents

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "fa", "symbol_id": "idA"}],
        "src/b.cpp": [{"name": "fb", "symbol_id": "idB"}],
    }
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    owed_a: dict[str, Any] = {}
    owed_b: dict[str, Any] = {}
    await owe_dependents(repo, cfg, owed_a, ["src/a.cpp"])
    await owe_dependents(repo, cfg, owed_b, ["src/b.cpp"])
    assert set(_owed(repo)) == {"src/a.cpp", "src/b.cpp"}, "the second keeps the first's paths"
    repo.symbols["src/s.cpp"] = [{"name": "old", "symbol_id": "id0"}]
    await owe_dependents(repo, cfg, owed_b, ["src/s.cpp"])
    repo.symbols["src/s.cpp"] = [{"name": "new", "symbol_id": "id1"}]  # B's write lands
    await owe_dependents(repo, cfg, owed_a, ["src/s.cpp"])
    assert _owed(repo)["src/s.cpp"] == [["old", "id0"]], "the older record stays"

    async def fake_run(*a: Any, **k: Any) -> Any:
        return None, None

    class _Emb:
        model_name = "m"

    with (
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await resolve_owed_dependents(
            repo, cfg, SHA, owed_a, result=ingest_budget.CodeIngestResult()
        )
    assert _owed(repo) == {
        "src/b.cpp": [["fb", "idB"]],
        "src/s.cpp": [["old", "id0"]],
    }, "the first clears only what it ran over: s.cpp is still B's to run"

    with (
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await resolve_owed_dependents(
            repo, cfg, SHA, owed_b, result=ingest_budget.CodeIngestResult()
        )
    assert _owed(repo) == {}, "B clears its own, the shared path with them"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_writer_whose_clock_is_behind_keeps_the_paths_it_owes(tmp_path: Path) -> None:
    """A worker whose clock runs an hour ahead has written the record. A heal on a clock
    behind it adds a path under the claim, then a third writer settles the worker's path.
    Each write must replace the one before under FINAL, so the heal's path stays owed."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("code_index_state"))
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    worker = {
        "org": "o",
        "namespace": "n",
        "state_key": d.OWED_KEY,
        "state_value": "1",
        "detail": json.dumps({"paths": {"src/a.cpp": [["a", "id-a"]]}}),
        "updated_at": "2026-01-01 00:00:00",
        "version": time.time_ns() + 3600 * 10**9,
    }

    async def run() -> list[dict[str, Any]]:
        await ch.insert("loom.code_index_state", [worker])
        await d.owe(repo, "o", "n", {"src/b.cpp": [["b", "id-b"]]})
        seen = [await d.read_owed(repo, "o", "n")]
        await d.settle_owed(repo, "o", "n", {"src/a.cpp": [["a", "id-a"]]})
        seen.append(await d.read_owed(repo, "o", "n"))
        return seen

    both, after = asyncio.run(run())
    assert both == {"src/a.cpp": [["a", "id-a"]], "src/b.cpp": [["b", "id-b"]]}
    assert after == {"src/b.cpp": [["b", "id-b"]]}


@pytest.mark.asyncio
async def test_a_commit_reads_the_record_with_sequential_consistency(monkeypatch) -> None:
    """A killed step's record may sit on another replica: read stale and empty, the
    rounds would record the symbols the commit already wrote, and the step's delta
    would come out empty."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    sequential: list[bool] = []

    async def read_owed_record(repo, org, ns):
        sequential.append(sequential_reads_active())
        return {}, ""

    class _Git:
        @staticmethod
        async def diff_files(git_dir, base, sha):
            return []

        @staticmethod
        async def commit_subject(git_dir, sha):
            return ""

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(d, "read_owed_record", read_owed_record)
    monkeypatch.setattr(ingest_commit, "_refresh_unit_risk", nothing)
    await ingest_commit._ingest_commit(
        _Repo(),
        "o",
        "n",
        "/g",
        "b" * 40,
        SHA,
        embedder=SimpleNamespace(model_name="m"),
        llm=None,
        describe=False,
        prefixes=("src/",),
        result=ingest_budget.CodeIngestResult(),
        build_pack=None,
        estimate_tokens=None,
        build_row=None,
        gitrepo=_Git,
        ingest_file=object(),
        tombstone_file=object(),
    )
    assert sequential == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["symbol_read", "settle"])
async def test_a_commit_step_whose_record_read_or_settle_fails_is_recorded_not_raised(
    monkeypatch, fails: str
) -> None:
    """The step's own reads and writes of the record fail like the step: recorded, the
    record kept for the next step, and the commit lands."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    repo = _Repo()
    owed = {"src/a.cpp": [["kept", "idK"]]}
    await d.owe(repo, "o", "n", owed)

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("ch down")

    async def fake_run(repo_, org, ns, **kw):
        return None, None

    if fails == "symbol_read":
        monkeypatch.setattr(repo, "live_symbols_for_paths", boom)
    else:
        monkeypatch.setattr(d, "settle_owed", boom)
    result = ingest_budget.CodeIngestResult()
    with patch("server.code.app.index.dependents.run_for_commit", new=fake_run):
        await ingest_commit._resolve_owed(
            repo,
            "o",
            "n",
            "/g",
            SHA,
            owed,
            embedding_model="m",
            gitrepo=SimpleNamespace(show_file=object()),
            ingest_file=object(),
            denylist=Denylist(),
            result=result,
        )
    assert result.errors == [f"{SHA[:12]} dependents: RuntimeError"]
    assert _owed(repo) == owed, "the record stays for the next step"


class _LaggingRepo(_Repo):
    """A replica that has not seen the commit's writes yet: an ordinary read answers the
    symbols as they were before them, a sequential read the ones the writes left."""

    def __init__(self, before, after):
        super().__init__()
        self.before, self.after = before, after
        self.reads: list[bool] = []

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        sequential = sequential_reads_active()
        self.reads.append(sequential)
        rows = self.after if sequential else self.before
        return {p: list(rows.get(p, [])) for p in paths}


@pytest.mark.asyncio
async def test_a_retried_commit_step_reads_past_a_lagging_replica(monkeypatch) -> None:
    """The record says `lib.cpp` had no symbols; the commit added `helper`. A step whose
    reads land on a replica that lags the writes sees no change, resolves nothing and
    clears the record. The step reads the symbols after the writes, and resolves, where
    the writes landed, so the retry after a failed step binds the caller."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    repo = _LaggingRepo(before={}, after={"src/lib.cpp": [{"name": "helper", "symbol_id": "idH"}]})
    owed: dict[str, Any] = {"src/lib.cpp": []}
    await d.owe(repo, "o", "n", owed)
    runs: list[tuple[set[str], bool]] = []

    async def fails(*a, **k):
        raise RuntimeError("ch down")

    async def fake_run(repo_, org, ns, **kw):
        runs.append((set(kw["delta"].names_added), sequential_reads_active()))
        return None, None

    step = {
        "embedding_model": "m",
        "gitrepo": SimpleNamespace(show_file=object()),
        "ingest_file": object(),
        "denylist": Denylist(),
        "result": ingest_budget.CodeIngestResult(),
    }
    with patch("server.code.app.index.dependents.run_for_commit", new=fails):
        await ingest_commit._resolve_owed(repo, "o", "n", "/g", SHA, owed, **step)
    assert _owed(repo) == owed, "the failed step keeps the record"
    with patch("server.code.app.index.dependents.run_for_commit", new=fake_run):
        await ingest_commit._resolve_owed(repo, "o", "n", "/g", SHA, _owed(repo), **step)
    assert runs == [({"helper"}, True)], "the retry sees helper and resolves where it landed"
    assert repo.reads and all(repo.reads)
    assert _owed(repo) == {}


@pytest.mark.asyncio
async def test_a_round_records_its_symbols_past_a_lagging_replica(monkeypatch) -> None:
    """A round records what its paths held before it writes them, read where the last
    writes landed, not a lagging replica's older rows."""
    from server.code.app.index import pass_commit as ingest_commit

    repo = _LaggingRepo(before={}, after={"src/a.cpp": [{"name": "kept", "symbol_id": "idK"}]})
    seen: list[dict[str, Any]] = []

    async def stop(*a: Any, **k: Any) -> None:
        seen.append(_owed(repo))
        raise RuntimeError("stop after the record")

    class _Reads:
        hits = misses = 0

        def __init__(self, *a: Any, **k: Any) -> None:
            return None

        async def prefetch(self, *a: Any, **k: Any) -> None:
            return None

        async def flush(self) -> None:
            return None

    from server.code.app.index import round_reads

    monkeypatch.setattr(round_reads, "RoundReads", _Reads)
    monkeypatch.setattr(ingest_commit, "_prefetch_round_models", stop)

    class _Git:
        @staticmethod
        async def show_file(git_dir, sha, path, max_bytes=0):
            return b"int x;"

    from server.code.app.index import pass_budget as ingest_budget

    with pytest.raises(RuntimeError):
        await ingest_commit._ingest_commit_files(
            repo,
            "o",
            "n",
            "/g",
            SHA,
            [SimpleNamespace(path="src/a.cpp", status="M")],
            embedder=None,
            llm=None,
            describe=False,
            embed_reuse_from="",
            denylist=Denylist(),
            result=ingest_budget.CodeIngestResult(),
            gitrepo=_Git,
            ingest_file=object(),
            tombstone_file=object(),
            owed={},
        )
    assert seen == [{"src/a.cpp": [["kept", "idK"]]}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner", "skip"), [("", 0), ("base", 0), ("sha", 0), ("sha", 1)])
async def test_an_earlier_record_runs_at_the_revision_whose_writes_it_holds(
    monkeypatch, owner: str, skip: int
) -> None:
    """Before a commit writes, the record an earlier step left runs at the revision the
    record keeps: the previous commit's, or the commit's own when its rounds wrote it
    (a resumed slice, or its only round, whose cursor still reads 0), else, for a
    reconcile's, the commit the index holds (`base_sha`). Its sibling texts are read at
    that same revision, not at the commit the pass is ingesting."""
    from server.code.app.index import ingest_resolve
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    repo = _Repo()
    repo.symbols = {"src/a.cpp": []}
    base = "b" * 40
    at = {"": "", "base": base, "sha": SHA}[owner]
    await d.owe(repo, "o", "n", {"src/a.cpp": [["gone", "idG"]]}, sha=at)
    revisions: list[str] = []
    text_sources: list[tuple[str, str] | None] = []

    async def fake_run(repo_, org, ns, **kw):
        revisions.append(kw["commit_sha"])
        text_sources.append(ingest_resolve._GIT_TEXT_SOURCE.get())
        return None, None

    class _Git:
        @staticmethod
        async def diff_files(git_dir, base_sha, sha):
            return []

        @staticmethod
        async def commit_subject(git_dir, sha):
            return ""

        show_file = object()

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(ingest_commit, "_refresh_unit_risk", nothing)
    # the pass reads sibling texts at the commit it ingests, as `pass_stream` sets it
    with (
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        ingest_budget.git_text_source("/g", SHA),
    ):
        await ingest_commit._ingest_commit(
            repo,
            "o",
            "n",
            "/g",
            base,
            SHA,
            embedder=SimpleNamespace(model_name="m"),
            llm=None,
            describe=False,
            prefixes=("src/",),
            result=ingest_budget.CodeIngestResult(),
            build_pack=None,
            estimate_tokens=None,
            build_row=None,
            gitrepo=_Git,
            ingest_file=object(),
            tombstone_file=object(),
            skip=skip,
        )
    assert revisions == [at or base]
    assert text_sources == [("/g", at or base)]
    assert _owed(repo) == {}
    assert d.owed_revision(repo.state) == "", "a settled record keeps no revision"


@pytest.mark.asyncio
async def test_the_record_keeps_its_revision_while_it_owes_anything() -> None:
    """A record that owes paths keeps the revision of the writes it holds; one emptied
    and written again takes the new writer's."""
    repo = _Repo()
    await d.owe(repo, "o", "n", {"a": []}, sha="A")
    await d.owe(repo, "o", "n", {"b": []}, sha="B")
    assert (set(_owed(repo)), d.owed_revision(repo.state)) == ({"a", "b"}, "A")
    await d.settle_owed(repo, "o", "n", {"a": []})
    assert (set(_owed(repo)), d.owed_revision(repo.state)) == ({"b"}, "A")
    await d.settle_owed(repo, "o", "n", {"b": []})
    await d.owe(repo, "o", "n", {"c": []}, sha="C")
    assert (set(_owed(repo)), d.owed_revision(repo.state)) == ({"c"}, "C")


def test_deferred_lookups_survive_a_failed_page_write_and_replay(monkeypatch) -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 1)
    key = file_symbol_id("provider.ts")
    repo = _Repo(edges_to={key: [_edge(p, key, 1, "includes") for p in ("a.ts", "b.ts")]})
    delta = d.CommitDelta(touched_paths={"provider.ts"})
    for _ in range(2):
        (_, deps), seen = _run(repo, delta, stop_after=0)
        assert not seen and deps.pending_total == 0 and deps.scans == 1
    assert not repo.calls
    with patch.object(repo, "set_state", side_effect=ConnectionError("write failed")):
        with pytest.raises(ConnectionError):
            _drain(repo, 1)
    assert _drain(repo, 1) == ["a.ts"]
    assert _drain(repo, 1) == ["b.ts"]
    assert not _drain(repo, 1)


@pytest.mark.asyncio
async def test_a_drain_keeps_a_path_queued_again_while_the_batch_runs() -> None:
    repo = _Repo()
    await d.write_pending(repo, "o", "n", ["src/a.cpp"], head=SHA)
    _, show_file, _ = _fakes()

    async def changed_again(*args, **kwargs):
        await d.enqueue_pending(
            repo, "o", "n", ["src/a.cpp"], head="d" * 40, touched=[], pending_max=1, pages=[]
        )
        return SimpleNamespace()

    result = await d.drain_pending(
        repo,
        "o",
        "n",
        head=SHA,
        git_dir="/g",
        budget=1,
        show_file=show_file,
        ingest_file=changed_again,
        embedding_model="m",
    )
    assert result.files == result.remaining == 1
    paths, detail = await d.read_pending(repo, "o", "n")
    assert paths == ["src/a.cpp"] and detail["head"] == "d" * 12


def test_a_full_cursor_record_leaves_the_first_lookup_intact(monkeypatch) -> None:
    # room for the first lookup and its id in a checkpoint, not for the second lookup
    monkeypatch.setattr(d, "_SCAN_BYTES", 4300 + d._ID_COST)
    repo = _Repo()
    _run(repo, d.CommitDelta(symbols_tombstoned={"x"}), stop_after=0)
    with pytest.raises(d.ScanQueueFull, match="at lookup 1 of 1,"):
        _run(repo, d.CommitDelta(symbols_tombstoned={"y" * 150}), stop_after=0)
    paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
    assert paths == [] and [scan.keys for scan in detail["scans"]] == [("x",)]


def test_a_drain_whose_own_write_passes_the_record_limit_fails_with_the_text_its_fix_names(
    monkeypatch,
) -> None:
    """The drain is not waiting for a drain: a plain RuntimeError, not ScanQueueFull, whose
    text the dependents_backlog fix quotes as the case a larger budget does not help."""
    from server.code.domain.index import tier_health

    repo = _Repo(edges_to={"a": [_edge("a.cpp", "a")], "b": [_edge("b.cpp", "b")]})
    scans = [["retired", ["a"], ""], ["retired", ["b"], ""]]
    detail = {"since": 1, "scans": scans, "resume": None}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "2", "detail": json.dumps(detail)}
    # the drain reads the first lookup and writes the second back, past the limit
    monkeypatch.setattr(d, "_SCAN_BYTES", 100)
    with pytest.raises(RuntimeError) as caught:
        _drain(repo, 3)
    assert type(caught.value) is RuntimeError
    assert str(caught.value) in tier_health.fix_for("dependents_backlog", "")


def test_one_drain_leg_reads_every_saved_lookup_while_its_budget_lasts(monkeypatch) -> None:
    """A drain stages a lookup's page only when it starts on an empty path queue, so the leg
    drains once for each lookup."""
    from unittest.mock import AsyncMock

    from server.code.app.index import denylist, gitrepo, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, PassBudget, RepoPass
    from server.embedding import embedder

    monkeypatch.setattr(settings, "code_ingest_dependents_drain_per_pass", 10)
    repo = _Repo(edges_to={key: [_edge(f"src/{key}.cpp", key)] for key in ("x", "y")})
    for key in ("x", "y"):
        _run(repo, d.CommitDelta(symbols_tombstoned={key}), stop_after=0)
    paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
    assert paths == [] and [scan.keys for scan in detail["scans"]] == [("x",), ("y",)]
    seen, show_file, ingest_file = _fakes()
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(denylist, "load_denylist", AsyncMock(return_value=Denylist()))
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    result = CodeIngestResult()
    plan = RepoPass(cfg, repo, SHA, SHA, False, walk=True)
    asyncio.run(ingest_pass._drain_leg(plan, result, PassBudget(0.0, 1e12)))
    assert [path for path, _ in seen] == ["src/x.cpp", "src/y.cpp"]
    assert result.dependents_drained == 2
    paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
    assert paths == [] and not detail["scans"]


def test_a_failing_path_yields_to_the_next_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 1)
    repo = _Repo(misses=[_miss("foo", p) for p in ("src/boom.cpp", "src/caller.cpp")])
    _run(
        repo,
        d.CommitDelta(names_removed={"foo"}),
        max_files=0,
        pending_max=1,
        closure_enabled=False,
    )
    assert _drain(repo, 3) == ["src/boom.cpp"]
    assert _drain(repo, 3) == ["src/caller.cpp"]
    assert _drain(repo, 3) == ["src/boom.cpp"]
    paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
    assert paths == ["src/boom.cpp"] and not detail["scans"]


@pytest.mark.asyncio
async def test_bootstrap_drains_both_lookups_before_the_next_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from server.code.app.index import bootstrap, denylist, gitrepo
    from server.code.domain.extract.treesitter import file_symbol_id
    from server.embedding import embedder

    # Just enough space for one slice's import and type-reader lookups.
    monkeypatch.setattr(d, "_SCAN_BYTES", 9000)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_drain_per_pass", 2)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 1)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    modules = ["p0.py", "p1.py", "p2.py"]
    repo = _Repo()
    read = repo.get_state

    async def lagging_read(org, ns, key):
        if key == d.DEPENDENTS_SCANS_KEY and not sequential_reads_active():
            return "0"
        return await read(org, ns, key)

    monkeypatch.setattr(repo, "get_state", lagging_read)
    for i, key in enumerate(map(file_symbol_id, modules)):
        repo.edges_to[key] = [
            _edge(f"import{i}.py", key, 1, "includes"),
            _edge(f"read{i}.py", key, 1, "uses_type"),
        ]
    rules = Denylist()
    seen, show_file, ingest_file = _fakes()
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(gitrepo, "ls_tree", AsyncMock(return_value=modules))
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(denylist, "load_denylist", AsyncMock(return_value=rules))
    monkeypatch.setattr(bootstrap, "bootstrap_embedder", lambda: None)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    for i in range(3):
        assert "git_head" not in repo.state
        progress = await bootstrap.index_slice(cfg, repo, SHA, max_files=1)
        assert progress["done"] == i + 1
    assert repo.state["git_head"]["value"] == SHA
    assert [p for p, _ in seen] == [
        "p0.py",
        "import0.py",
        "read0.py",
        "p1.py",
        "import1.py",
        "read1.py",
        "p2.py",
    ]
    assert all(opts["denylist"] is rules for _, opts in seen)
    _, detail = await d.read_pending(repo, "o", "n")
    assert len(detail["scans"]) == 2


@pytest.mark.asyncio
async def test_a_first_index_slice_that_finds_the_scan_record_full_runs_again_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slice raises before it saves its cursor, so each pass ingests the same files
    again until the record has room."""
    from unittest.mock import AsyncMock

    from server.code.app.index import bootstrap, denylist, gitrepo
    from server.code.domain.extract.treesitter import file_symbol_id
    from server.embedding import embedder

    monkeypatch.setattr(d, "_SCAN_BYTES", 200)  # no room for the slice's first lookup
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 0)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    key = file_symbol_id("p0.py")
    repo = _Repo(edges_to={key: [_edge("import0.py", key, 1, "includes")]})
    seen, show_file, ingest_file = _fakes()
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(gitrepo, "ls_tree", AsyncMock(return_value=["p0.py", "p1.py"]))
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    monkeypatch.setattr(denylist, "load_denylist", AsyncMock(return_value=Denylist()))
    monkeypatch.setattr(bootstrap, "bootstrap_embedder", lambda: None)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    for _ in range(2):
        with pytest.raises(d.ScanQueueFull, match="at lookup 1 of "):
            await bootstrap.index_slice(cfg, repo, SHA, max_files=1)
        assert bootstrap.CURSOR_KEY not in repo.state
    monkeypatch.setattr(d, "_SCAN_BYTES", 9000)
    progress = await bootstrap.index_slice(cfg, repo, SHA, max_files=1)
    assert progress["done"] == 1
    assert [p for p, _ in seen] == ["p0.py", "p0.py", "p0.py"]


def test_one_oversized_commit_admits_its_unread_batches_across_drains(monkeypatch) -> None:
    # The first eight reads find no callers. Only one unread batch fits.
    monkeypatch.setattr(d, "_SCAN_BYTES", 15000)
    ids = [f"s{i:05}" for i in range(10001)]
    delta = d.CommitDelta(symbols_tombstoned=set(ids))
    repo = _Repo(edges_to={key: [_edge(f"{key}.cpp", key)] for key in ids[8000::1000]})
    # eleven lookups of up to 1000 targets; each refusal names the first that did not fit
    for key, at in zip(ids[8000:10000:1000], (10, 11), strict=True):
        with pytest.raises(d.ScanQueueFull, match=f"at lookup {at} of 11,"):
            _run(repo, delta)
        assert _drain(repo, 3) == [f"{key}.cpp"]
    _run(repo, delta)
    assert _drain(repo, 3) == ["s10000.cpp"]
    assert not _drain(repo, 3)


def _checkpoint(repo: _Repo) -> list[Any] | None:
    """The scan record's checkpoint: the step it names and the lookups that step saved."""
    return json.loads(repo.state[d.DEPENDENTS_SCANS_KEY]["detail"])["resume"]


def _drain_all(repo: _Repo) -> list[str]:
    """Drain until no path or lookup is queued; the paths re-extracted, in order."""
    seen: list[str] = []
    while True:
        paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
        if not (paths or detail["scans"]):
            return seen
        seen += _drain(repo, 10)


def _retired(ids: list[str]) -> str:
    return d._lookup_id(Scan("retired", tuple(ids)))


def test_a_lookup_whose_targets_change_between_retries_is_saved_again_and_the_old_dropped(
    monkeypatch,
) -> None:
    """A retry reads its lookups again, here with a target of the first batch replaced in
    place. It saves the changed batch as a new one and drops the old one from the checkpoint,
    so the step reads the replaced target no more once the cursor saved before is drained."""
    monkeypatch.setattr(d, "_SCAN_BYTES", 15000)  # one unread batch of 1000 targets fits
    ids = [f"s{i:05}" for i in range(3000)]
    moved = [*ids[:500], "s00500z", *ids[501:]]
    callers = {
        "s00000": "first.cpp",
        "s00500": "old.cpp",
        "s00500z": "new.cpp",
        "s01000": "second.cpp",
        "s02000": "third.cpp",
    }
    repo = _Repo(edges_to={key: [_edge(path, key)] for key, path in callers.items()})

    def retry(targets: list[str]) -> None:
        delta = d.CommitDelta(touched_paths={"src/def.cpp"}, symbols_tombstoned=set(targets))
        _run(repo, delta, stop_after=0)  # every batch is left for the drain

    with pytest.raises(d.ScanQueueFull, match="at lookup 2 of 3,"):
        retry(ids)
    assert _checkpoint(repo)[1] == [_retired(ids[:1000])]
    assert _drain_all(repo) == ["first.cpp", "old.cpp"]
    read = []
    for at in (2, 3):
        with pytest.raises(d.ScanQueueFull, match=f"at lookup {at} of 3,"):
            retry(moved)
        assert _retired(ids[:1000]) not in _checkpoint(repo)[1]
        read += _drain_all(repo)
    retry(moved)
    read += _drain_all(repo)
    assert read == ["first.cpp", "new.cpp", "second.cpp", "third.cpp"]
    assert _checkpoint(repo) is None


def test_a_checkpoint_lists_its_own_steps_lookups_and_clears_when_the_step_completes(
    monkeypatch,
) -> None:
    """The record names the step by its revision and files and lists 128-bit lookup ids. A
    retry of another step, other files or another revision, reads none of them: it starts at
    its first lookup and its checkpoint replaces the list. The step that completes clears
    it."""
    monkeypatch.setattr(d, "_SCAN_BYTES", 15000)  # one unread batch of 1000 targets fits
    ids = [f"s{i:05}" for i in range(3000)]
    batches = [_retired(ids[i : i + 1000]) for i in range(0, 3000, 1000)]
    repo = _Repo()

    def retry(touched: set[str], sha: str = SHA) -> None:
        delta = d.CommitDelta(touched_paths=touched, symbols_tombstoned=set(ids))
        _run(repo, delta, commit_sha=sha, stop_after=0)

    for at in (2, 3):
        with pytest.raises(d.ScanQueueFull, match=f"at lookup {at} of 3,"):
            retry({"a.cpp"})
        _drain_all(repo)
    step, saved, listed = _checkpoint(repo)
    assert saved == sorted(batches[:2]) and listed == 3
    assert all(len(bytes.fromhex(lookup)) == 16 for lookup in saved), "128 bits each"
    for touched, sha in (({"b.cpp"}, SHA), ({"a.cpp"}, "d" * 40)):
        with pytest.raises(d.ScanQueueFull, match="at lookup 2 of 3,"):
            retry(touched, sha)
        other, saved, _listed = _checkpoint(repo)
        assert other != step and saved == [batches[0]]
        step = other
        _drain_all(repo)
    with pytest.raises(d.ScanQueueFull, match="at lookup 3 of 3,"):
        retry({"a.cpp"}, "d" * 40)
    _drain_all(repo)
    retry({"a.cpp"}, "d" * 40)
    assert _checkpoint(repo) is None


def test_a_checkpoint_an_earlier_build_wrote_starts_the_step_at_its_first_lookup(
    monkeypatch,
) -> None:
    """An earlier build checkpoints a step as a hash of its listed lookups and a position.
    This build reads no lookup from it: the step saves from its first lookup and writes a
    checkpoint of its own."""
    monkeypatch.setattr(d, "_SCAN_BYTES", 15000)  # one unread batch of 1000 targets fits
    ids = [f"s{i:05}" for i in range(3000)]
    repo = _Repo()
    detail = {"since": None, "scans": [], "resume": ["f" * 64, 2]}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "0", "detail": json.dumps(detail)}
    delta = d.CommitDelta(touched_paths={"src/def.cpp"}, symbols_tombstoned=set(ids))
    with pytest.raises(d.ScanQueueFull, match="at lookup 2 of 3,"):
        _run(repo, delta, stop_after=0)
    step, saved, listed = _checkpoint(repo)
    assert step != "f" * 64 and saved == [_retired(ids[:1000])] and listed == 3


def test_a_step_whose_lookups_keep_changing_saves_more_each_retry_and_completes(
    monkeypatch,
) -> None:
    """Each retry reads the step's lookups from rows that moved since the last: one target
    of a batch the step already saved is replaced, so that batch is saved again. Two batches
    fit per retry, so the saved count still climbs by one each time and the step completes
    with every batch as it is when it completes."""
    monkeypatch.setattr(d, "_SCAN_BYTES", 30000)  # two unread batches of 1000 targets fit
    targets = [f"s{i:05}" for i in range(10_000)]
    repo = _Repo()
    counts = []
    for retry in range(10):
        if retry:
            changed = (retry - 1) * 1000 + 500  # a batch saved on an earlier retry
            targets[changed] = f"{targets[changed]}m{retry}"
        delta = d.CommitDelta(touched_paths={"src/def.cpp"}, symbols_tombstoned=set(targets))
        try:
            _run(repo, delta, stop_after=0)
        except d.ScanQueueFull:
            _step, saved, listed = _checkpoint(repo)
            assert listed == 10
            counts.append(len(saved))
            _drain_all(repo)
            continue
        break
    assert counts == list(range(2, 2 + len(counts))) and len(counts) == 8, counts
    assert _checkpoint(repo) is None
    paths, detail = asyncio.run(d.read_pending(repo, "o", "n"))
    lists = [list(scan.keys) for scan in detail["scans"]]
    assert lists == [targets[7000:8000], targets[9000:]], "the last retry's two, as they are"


def test_target_batches_end_at_the_limit_or_at_a_target_its_hash_chooses() -> None:
    """The batches hold every target once, in order, and none is empty: a batch ends after
    1000 targets, or at a target whose hash ends it."""
    from server.code.app.index.dependent_pages import _ends_batch

    plain = [t for t in (f"t{i:05}" for i in range(10_000)) if not _ends_batch(t)][:2500]
    batches = target_batches(plain)
    assert [len(batch) for batch in batches] == [1000, 1000, 500]
    assert [t for batch in batches for t in batch] == plain
    end = next(t for t in (f"e{i:05}" for i in range(10_000)) if _ends_batch(t))
    targets = [*plain[:9], end, *plain[9:20]]
    assert target_batches(targets) == [tuple(targets[:10]), tuple(targets[10:])]
    assert target_batches([end]) == [(end,)] and target_batches([]) == []


def test_an_ambiguous_target_added_between_retries_changes_only_its_own_batch(
    monkeypatch,
) -> None:
    """The ambiguous targets come from the live name table, which a compiler tier keeps
    writing while a step waits. A definition added between retries changes the batch its id
    falls in and no other, so the retry keeps every other batch it saved and saves more."""
    from server.code.app.index import dependent_pages

    monkeypatch.setattr(d, "_SCAN_BYTES", 40000)  # a few unread batches fit
    ids = [f"s{i:05}" for i in range(6000)]
    table = {"func": [(key, "func", "function") for key in ids]}
    repo = _Repo(table=table)

    def retry() -> set[str]:
        delta = d.CommitDelta(touched_paths={"src/def.cpp"}, names_added={"func"})
        with pytest.raises(d.ScanQueueFull):
            _run(repo, delta, stop_after=0)  # every batch is left for the drain
        _drain_all(repo)
        return set(_checkpoint(repo)[1])

    before = target_batches(ids)
    lookups = [d._lookup_id(Scan("ambiguous", batch)) for batch in before]
    saved = retry()
    assert saved == set(lookups[: len(saved)])
    # A saved batch its last target's hash ends, with room for a target after its first.
    at = next(
        i
        for i in range(len(saved))
        if 1 < len(before[i]) < 1000 and dependent_pages._ends_batch(before[i][-1])
    )
    added = f"{before[at][0]}a"
    assert not dependent_pages._ends_batch(added)
    table["func"].append((added, "func", "function"))
    after = target_batches(sorted([*ids, added]))
    assert [batch for batch in after if batch not in before] == [
        tuple(sorted([*before[at], added]))
    ]
    kept = retry()
    assert saved - kept == {lookups[at]}
    assert len(kept) > len(saved)


@pytest.mark.asyncio
async def test_settling_the_last_owed_path_clears_the_checkpoint_and_keeps_the_cursors() -> None:
    """A retry that reads all of its step's lookups completes without rewriting the scan
    record, so the record can still hold the step's checkpoint. Settling the last owed path
    clears it, and a later step at the same revision over the same paths reads every lookup.
    A record that still owes a path keeps it."""
    repo = _Repo()
    await d.owe(repo, "o", "n", {"a.cpp": [["f", "1"]], "b.cpp": [["g", "2"]]}, sha=SHA)
    checkpoint = ["s" * 64, ["0" * 32], 3]
    detail = {"since": 1, "scans": [["retired", ["x"], ""]], "resume": checkpoint}
    repo.state[d.DEPENDENTS_SCANS_KEY] = {"value": "1", "detail": json.dumps(detail)}
    await d.settle_owed(repo, "o", "n", {"a.cpp": [["f", "1"]]})
    assert _checkpoint(repo) == checkpoint
    await d.settle_owed(repo, "o", "n", {"b.cpp": [["g", "2"]]})
    assert _checkpoint(repo) is None
    _paths, left = await d.read_pending(repo, "o", "n")
    assert left["scans"] == [Scan("retired", ("x",))] and left["since"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
async def test_two_pending_commits_share_the_earlier_repairs_checkpoint(
    monkeypatch: pytest.MonkeyPatch, scheduled: bool, recorded: bool
) -> None:
    """A's first eight reads miss. Only one further batch fits. In each round the next
    commit retries A before the drain leg runs, and the retirement walk after it."""
    from unittest.mock import AsyncMock

    from server.code.app.index import (
        denylist,
        gitrepo,
        ingest_pass,
        ingest_resolve,
        pass_commit,
        reconcile,
    )
    from server.code.app.index.pass_budget import (
        CodeIngestResult,
        PassBudget,
        RepoPass,
        git_text_source,
    )
    from server.embedding import embedder

    monkeypatch.setattr(d, "_SCAN_BYTES", 15000)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_enabled", scheduled)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    monkeypatch.setattr(ingest_pass, "_retire_scan_due", lambda *args: False)
    monkeypatch.setattr(ingest_pass, "scope_at", AsyncMock(return_value=lambda path: True))
    monkeypatch.setattr(pass_commit, "_refresh_unit_risk", AsyncMock())
    monkeypatch.setattr(denylist, "load_denylist", AsyncMock(return_value=Denylist()))
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    earlier, tip = "a" * 40, "b" * 40
    monkeypatch.setattr(
        reconcile, "find_stale_paths", AsyncMock(return_value=reconcile.ReconcileResult(tip))
    )
    ids = [f"s{i:05}" for i in range(10001)]
    repo = _Repo(edges_to={key: [_edge(f"{key}.cpp", key)] for key in ids[8000::1000]})
    await repo.set_state("o", "n", "git_head", earlier)
    await d.owe(
        repo,
        "o",
        "n",
        {"removed.cpp": [["gone", key] for key in ids]},
        sha=earlier if recorded else "",
    )
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    seen, show_file, ingest_file = _fakes()
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(gitrepo, "diff_files", AsyncMock(return_value=[]))
    monkeypatch.setattr(gitrepo, "commit_subject", AsyncMock(return_value=""))
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    revisions = []
    run = d.run_for_commit

    async def record_revision(*a, **kw):
        revisions.append((kw["commit_sha"], ingest_resolve._GIT_TEXT_SOURCE.get()))
        return await run(*a, **kw)

    monkeypatch.setattr(d, "run_for_commit", record_revision)
    committed, waits = False, 0
    with git_text_source(cfg.git_dir, tip):
        for _ in range(3):
            result = CodeIngestResult()
            try:
                await pass_commit._ingest_commit(
                    repo,
                    "o",
                    "n",
                    cfg.git_dir,
                    earlier,
                    tip,
                    embedder=SimpleNamespace(model_name="m"),
                    llm=None,
                    describe=False,
                    prefixes=("",),
                    result=result,
                    build_pack=None,
                    estimate_tokens=None,
                    build_row=None,
                    gitrepo=gitrepo,
                    ingest_file=ingest_file,
                    tombstone_file=None,
                )
                committed = True
            except d.ScanQueueFull:
                waits += 1  # the commit waits for the drain
            # the pass's order: the commits, the drain leg, then the walk
            plan = RepoPass(cfg, repo, tip, earlier, False, walk=True)
            await ingest_pass._drain_leg(plan, result, PassBudget(0.0, 1e12))
            await ingest_pass._retire_refused(repo, cfg, tip, result)
            await ingest_pass._maybe_reconcile(repo, cfg, tip, result)
    assert [path for path, _ in seen] == ["s08000.cpp", "s09000.cpp", "s10000.cpp"]
    assert set(revisions) == {(earlier, (cfg.git_dir, earlier))}
    assert committed and waits, "the first try waits: only one unread batch fits"
    assert await d.read_owed(repo, "o", "n") == {}


def test_a_deadline_keeps_unstarted_paths_ahead_of_lookups_after_a_failure(monkeypatch) -> None:
    now = 0.0
    monkeypatch.setattr(d, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    monkeypatch.setattr(settings, "code_ingest_dependents_concurrency", 1)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 2)
    repo = _Repo(misses=[_miss("foo", p) for p in ("a.cpp", "b.cpp", "c.cpp")])
    _run(
        repo,
        d.CommitDelta(names_removed={"foo"}),
        max_files=0,
        pending_max=2,
        closure_enabled=False,
    )
    _, show_file, _ = _fakes()

    async def fail(*args, path, **kwargs):
        nonlocal now
        now += 1
        raise ValueError("parse")

    result = asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/git",
            budget=2,
            show_file=show_file,
            ingest_file=fail,
            embedding_model="m",
            stop_after=0.5,
        )
    )
    assert result.errors == 1
    assert _drain(repo, 2) == ["b.cpp"]
    assert _drain(repo, 2) == ["c.cpp"]
    assert _drain(repo, 2) == ["a.cpp"]
