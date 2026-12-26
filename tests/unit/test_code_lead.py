"""The `lead` block of code.symbol and code.grep (`server.code.app.lead`): for one
definition, callers through overrides, test coverage and the PRs that changed it, compacted
from code.callers, code.coverage_claim and code.symbol_history. The legs run at once under
the op's `lead` budget as best-effort ClickHouse work; a leg that did not answer says why,
and `degraded` lists one that a failure, the lead's pool slots or a full pool left
unread."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import json
import math
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from server.code.api.models_grep import CodeGrepInput, CodeGrepOutput
from server.code.api.models_history import CodeSymbolHistoryOutput
from server.code.api.models_symbol import (
    CodeCallersInput,
    CodeCallersOutput,
    CodeEdgeWire,
    CodeSymbolOutput,
)
from server.code.api.models_testing import CodeCoverageClaimOutput
from server.code.app import at_commit, lead, registrations
from server.code.domain.index.symbol_history import PR_WINDOW
from server.code.domain.units import CodeUnit, estimate_json_tokens
from server.core import ch, request_work
from server.core.errors import NotFoundError, register_exception_handler
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp_call
from tests.unit.clock_fake import ManualClock
from tests.unit.nesting_transports import wire
from tests.unit.test_policy_row_namespace import _ALWAYS, _client_defaults, _rule, _Rules
from tests.unit.test_policy_row_namespace import rules as rules  # the fixture

pytestmark = pytest.mark.code_lead


def _edge(caller: str, path: str, line: int, **kw: Any) -> CodeEdgeWire:
    return CodeEdgeWire(
        edge_kind="calls",
        from_symbol=caller,
        to_symbol="DB::IStorage::read",
        from_symbol_id=caller,
        to_symbol_id="t",
        path=path,
        line=line,
        tier="scip",
        confidence=1.0,
        **kw,
    )


# ------------------------------------------------------------------ definitions


def test_the_block_covers_the_first_reachable_definition_with_its_id():
    rows = [
        {"qualified_name": "A::k", "path": "src/a.h", "start_line": 9, "kind": "variable"},
        {"qualified_name": "test_f", "path": "tests/test_a.py", "start_line": 1},
        {"qualified_name": "Intro", "path": "docs/a.md", "start_line": 1, "kind": "class"},
        {"qualified_name": "A::f", "path": "src/a.cpp", "start_line": 3, "symbol_id": "s1"},
        {"qualified_name": "A::B", "path": "src/b.cpp", "start_line": 5, "kind": "class"},
    ]
    assert lead.lead_definition(rows) == {
        "symbol": "A::f",
        "path": "src/a.cpp",
        "line": 3,
        "symbol_id": "s1",
    }
    assert lead.lead_definition(rows[:3]) is None
    # a Java record declaration
    record = {"qualified_name": "a.Point", "path": "src/a/Point.java", "kind": "record"}
    assert lead.lead_definition([rows[0], record])["symbol"] == "a.Point"


def test_a_grep_leads_with_the_definition_its_pattern_names_as_a_whole_identifier():
    rows = [{"symbol": "read"}, {"symbol": "get"}, {"symbol": "read_all"}, {"symbol": ""}]
    picked = lead.named_first(rows, ["reader.read_all(", "cache.get_or_load("])
    assert [r["symbol"] for r in picked] == ["read_all", "read", "get", ""]
    picked = lead.named_first(rows, ["x = get(key)"])
    assert [r["symbol"] for r in picked] == ["get", "read", "read_all", ""]


def test_the_pool_share_is_an_eighth_of_the_pool(monkeypatch):
    for size, share in ((64, 8), (16, 2), (4, 1), (0, 8)):
        monkeypatch.setattr(settings, "ch_pool_maxsize", size)
        assert lead.lead_slots() == share


def _unit(symbol: str, line: int) -> CodeUnit:
    return CodeUnit(path="src/a.cpp", start_line=line, symbol=symbol, body="void f() {}\n" * 20)


def test_the_block_takes_only_what_the_definitions_leave():
    block = [{"symbol": "A::f", "path": "src/a.cpp", "line": 3, "callers": {"count": 1}}]
    units = [_unit("A::g", 9), _unit("A::f", 3)]
    tokens = lead.fit(block, units, 0, 0)[1]
    assert tokens == estimate_json_tokens(block) > 0
    assert lead.fit(block, units, tokens + 100, 100) == (block, tokens)
    assert lead.fit(block, units, tokens + 100, 101) == ([], 0)
    assert lead.fit([], units, 5, 0) == ([], 0)


def test_the_block_rides_only_beside_its_definition():
    block = [{"symbol": "A::f", "path": "src/a.cpp", "line": 3}]
    assert lead.served(block, [_unit("A::g", 9), _unit("A::f", 3)]) == block
    assert lead.served(block, [_unit("A::g", 9)]) == []
    assert lead.fit(block, [_unit("A::g", 9)], 0, 0) == ([], 0)


# ------------------------------------------------------------------ compaction


def test_callers_lead_with_dispatch_and_put_registrations_last():
    out = CodeCallersOutput(
        edges=[
            _edge("DB::registerStorages", "src/register.cpp", 4, via="registration"),
            _edge("DB::select", "src/select.cpp", 10),
            _edge("DB::merge", "src/merge.cpp", 20, via_override="DB::MergeTree::read"),
            _edge("DB::select2", "src/select.cpp", 30),
        ],
        seed_symbols=["DB::IStorage::read"],
        dispatch_seeds=[{"symbol": "DB::MergeTree::read", "relation": "override"}],
        truncated=True,
    )
    entry = lead.callers_entry(out)
    assert entry["count"] == 4 and entry["files"] == 3
    assert entry["through_overrides"] == 1
    assert entry["dispatch"] == ["DB::MergeTree::read"]
    assert entry["top"] == [
        {
            "path": "src/merge.cpp",
            "line": 20,
            "caller": "DB::merge",
            "via_override": "DB::MergeTree::read",
        },
        {"path": "src/select.cpp", "line": 10, "caller": "DB::select"},
        {"path": "src/select.cpp", "line": 30, "caller": "DB::select2"},
    ]
    assert entry["truncated"] is True
    assert entry["epistemic"] == out.epistemic
    refused = CodeCallersOutput(edges=[], seed_symbols=[], ambiguous=True)
    assert lead.callers_entry(refused) == {"unread": "ambiguous"}


@pytest.mark.parametrize(
    ("measured", "state"),
    [
        ({"measured": True, "executed": True, "freshness": "verified"}, "executed"),
        (
            {"measured": True, "executed": False, "run_current": True, "freshness": "verified"},
            "unexecuted",
        ),
        # a run behind the index head, or one whose file changed, proves nothing unexecuted
        ({"measured": True, "executed": False, "run_current": False, "freshness": "verified"}, ""),
        ({"measured": True, "executed": False, "run_current": True, "freshness": "stale"}, ""),
        ({}, ""),
    ],
)
def test_coverage_says_what_a_verified_run_measured(measured, state):
    out = CodeCoverageClaimOutput(
        verdict="covered_by",
        strongest_tier="names_symbol",
        tests_total=5,
        tests=[
            {"test_path": "tests/a.py", "tier": "names_symbol", "evidence": "x"},
            {"test_path": "tests/b.py", "tier": "imports_file"},
        ],
        measured=measured,
    )
    entry = lead.tested_entry(out)
    assert entry["verdict"] == "covered_by" and entry["tests"] == 5
    assert entry["strongest_tier"] == "names_symbol"
    assert entry.get("measured", "") == state
    assert entry["top"] == [
        {"test_path": "tests/a.py", "tier": "names_symbol"},
        {"test_path": "tests/b.py", "tier": "imports_file"},
    ]


def test_history_drops_prs_whose_diff_does_not_name_the_definition():
    prs = [
        {
            "pr_number": 9,
            "title": "Refactor",
            "merged_at": "2026-11-02T10:00:00",
            "touches_symbol": "unknown",
        },
        {
            "pr_number": 8,
            "title": "Unrelated",
            "merged_at": "2026-11-01",
            "touches_symbol": "false",
        },
        {
            "pr_number": 7,
            "title": "Fix read " + "x" * 100,
            "merged_at": "2026-10-01",
            "touches_symbol": "true",
            "is_fix": True,
        },
    ]
    out = CodeSymbolHistoryOutput(
        prs=prs,
        summary={"prs_total": 3, "fix_prs": 1, "reverts": 0},
        tracker_namespace="tracker",
    )
    entry = lead.changed_entry(out)
    assert entry["prs"] == 3 and entry["level"] == "function" and entry["fixes"] == 1
    assert "reverts" not in entry
    assert [p["pr_number"] for p in entry["top"]] == [7, 9]
    assert entry["top"][0]["touches_symbol"] == "true" and entry["top"][0]["is_fix"] is True
    assert len(entry["top"][0]["title"]) == 80
    assert entry["top"][1] == {"pr_number": 9, "title": "Refactor", "merged_at": "2026-11-02"}
    # without a readable tracker the PRs are the file's
    file_level = CodeSymbolHistoryOutput(prs=prs, tracker_namespace="t", tracker_unavailable=True)
    assert lead.changed_entry(file_level)["level"] == "file"
    assert lead.changed_entry(CodeSymbolHistoryOutput(ambiguous=True)) == {"unread": "ambiguous"}
    unresolved = CodeSymbolHistoryOutput(causes=["symbol_unresolved"])
    assert lead.changed_entry(unresolved) == {"unread": "unresolved"}


# ------------------------------------------------------------------ at a commit

_OLD = at_commit.AtCommit(sha="a" * 40, head="b" * 40, git_dir="/mirror")
_AT_HEAD = at_commit.AtCommit(sha="b" * 40, head="b" * 40, git_dir="")


def _view(absent=(), changed=(), merges=("m9", "m10", "m11")) -> lead.View:
    return lead.View(at_commit.FilesAt(absent=set(absent), changed=set(changed)), set(merges))


def test_callers_at_an_older_commit_are_the_sites_in_files_it_holds():
    out = CodeCallersOutput(
        edges=[
            _edge("DB::select", "src/select.cpp", 10),
            _edge("DB::later", "src/later.cpp", 5),
            _edge("DB::merge", "src/merge.cpp", 20),
        ],
        seed_symbols=[],
    )
    entry = lead.callers_entry(out, _view(absent={"src/later.cpp"}, changed={"src/merge.cpp"}))
    assert entry["count"] == 2 and entry["files"] == 2 and entry["dropped"] == 1
    assert entry["top"] == [
        {"path": "src/select.cpp", "line": 10, "caller": "DB::select"},
        {"path": "src/merge.cpp", "line": 20, "caller": "DB::merge", "changed_since_at": True},
    ]
    assert "dropped" not in lead.callers_entry(out)


def test_coverage_at_an_older_commit_counts_the_tests_it_holds():
    out = CodeCoverageClaimOutput(
        verdict="covered_by",
        strongest_tier="exact_scoped",
        tests_total=3,
        tests=[
            {"test_path": "tests/new.py", "tier": "exact_scoped", "methods": ["grep"]},
            {"test_path": "tests/a.py", "tier": "short_name_grep", "methods": ["grep"]},
            {"test_path": "tests/b.py", "tier": "path_convention", "methods": ["path_convention"]},
        ],
        control={"symbol": "DB::f", "ok": True},
    )
    entry = lead.tested_entry(out, _view(absent={"tests/new.py"}, changed={"tests/b.py"}))
    # the op's verdict and strongest tier over the kept tests: the later test's
    # `exact_scoped` no longer covers it
    assert entry == {
        "verdict": "weak_evidence",
        "tests": 2,
        "strongest_tier": "short_name_grep",
        "top": [
            {"test_path": "tests/a.py", "tier": "short_name_grep"},
            {"test_path": "tests/b.py", "tier": "path_convention", "changed_since_at": True},
        ],
        "dropped": 1,
    }
    assert lead.tested_entry(out, _view())["verdict"] == "covered_by"
    # every test read left out: the head's links cannot say the commit's tests miss it
    gone = lead.tested_entry(out, _view(absent={"tests/new.py", "tests/a.py", "tests/b.py"}))
    assert gone["verdict"] == "unknown" and gone["top"] == [] and gone["dropped"] == 3
    assert "strongest_tier" not in gone
    # the op's own rules: a failed control decides nothing, a historical run's association
    # leaves weak evidence open, no test read is uncovered
    failed = out.model_copy(update={"control": {"ok": False}})
    assert lead.tested_entry(failed, _view())["verdict"] == "unknown"
    # a control a test reaching the definition proved holds only while the commit has one
    reach = {"test_path": "tests/new.py", "tier": "exact_scoped", "methods": ["calls_edge"]}
    by_unit = out.model_copy(
        update={"tests": [reach, *out.tests[1:]], "control": {"ok": True, "via": "unit_tests"}}
    )
    assert lead.tested_entry(by_unit, _view())["verdict"] == "covered_by"
    assert lead.tested_entry(by_unit, _view(absent={"tests/new.py"}))["verdict"] == "unknown"
    history = {"test_path": "tests/h.py", "tier": "file_reference", "methods": ["coverage_history"]}
    old_run = out.model_copy(update={"tests": [history]})
    assert lead.tested_entry(old_run, _view())["verdict"] == "unknown"
    none = CodeCoverageClaimOutput(verdict="uncovered", control={"ok": True})
    assert lead.tested_entry(none, _view())["verdict"] == "uncovered"
    # the head's run measured it unexecuted: at the commit that decides nothing
    run = {"measured": True, "executed": False, "run_current": True, "freshness": "verified"}
    weak = out.model_copy(update={"tests": out.tests[1:], "measured": run})
    assert lead.tested_entry(weak, _view())["verdict"] == "unknown"
    # tests past the rows read were never checked at the commit
    assert lead.tested_entry(out.model_copy(update={"tests_total": 300}), _view())["truncated"]
    assert "truncated" not in lead.tested_entry(out, _view())


def test_history_at_an_older_commit_keeps_the_prs_whose_merge_it_contains():
    prs = [
        {"pr_number": 12, "merge_sha": "m12", "touches_symbol": "true"},
        {"pr_number": 11, "merge_sha": "m11", "is_fix": True, "is_revert": True},
        {"pr_number": 10, "merge_sha": "m10", "touches_symbol": "false"},
        {"pr_number": 9, "merge_sha": "m9", "is_fix": True},
        {"pr_number": 8, "touches_symbol": "true"},
    ]
    out = CodeSymbolHistoryOutput(
        prs=prs, summary={"prs_total": 4, "fix_prs": 1, "reverts": 1}, tracker_namespace="t"
    )
    entry = lead.changed_entry(out, _view())
    # one with no merge commit recorded is left out; a revert is not also a fix; a PR whose
    # diff does not name the definition is neither kept nor dropped
    assert (entry["prs"], entry["dropped"], entry["fixes"], entry["reverts"]) == (2, 2, 1, 1)
    assert [p["pr_number"] for p in entry["top"]] == [11, 9]
    assert "truncated" not in entry
    # a full window that held a later PR may have left out ones the commit holds
    later = {"merge_sha": "m99", "touches_symbol": "false"}
    full = [{"pr_number": n, **later} for n in range(PR_WINDOW)]
    assert lead.changed_entry(CodeSymbolHistoryOutput(prs=full), _view())["truncated"] is True


def _repo_with_a_merged_branch(tmp_path: Path, monkeypatch) -> tuple[str, dict[str, str]]:
    """A repository whose line is base, m1 (a PR merged straight onto it), then M, the merge
    of a branch commit `bc` forked from base."""
    import subprocess

    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    wt = tmp_path / "w"
    wt.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(wt), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    shas: dict[str, str] = {}
    git("commit", "-q", "--allow-empty", "-m", "base")
    shas["base"] = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "topic")
    git("commit", "-q", "--allow-empty", "-m", "bc")
    shas["bc"] = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("commit", "-q", "--allow-empty", "-m", "m1")
    shas["m1"] = git("rev-parse", "HEAD")
    git("merge", "-q", "--no-ff", "-m", "M", "topic")
    shas["M"] = git("rev-parse", "HEAD")
    return str(wt / ".git"), shas


def test_the_prs_a_commit_holds_are_those_whose_merge_it_contains(monkeypatch, tmp_path):
    """Ancestry, not merge time: a branch commit holds the line only up to where it forked,
    and a merge the mirror lacks is not held. The commit's first-parent line is read once;
    only a merge it misses is walked."""
    git_dir, shas = _repo_with_a_merged_branch(tmp_path, monkeypatch)
    lost = "f" * 40
    # newest first, as the window lists them: M merges the branch commit bc
    merges = [lost, shas["M"], shas["m1"], shas["bc"]]
    prs = [
        {"pr_number": n, "merge_sha": sha, "touches_symbol": "true"}
        for n, sha in zip((4, 3, 2, 1), merges, strict=True)
    ]
    out = CodeSymbolHistoryOutput(prs=prs)
    walked: list[str] = []
    walk = at_commit.held

    async def held(at, commits, *, op):
        commits = list(commits)
        walked.extend(commits)
        return await walk(at, commits, op=op)

    monkeypatch.setattr(at_commit, "held", held)

    def kept(at: str, among: list[str] = merges) -> list[int]:
        pinned = at_commit.AtCommit(shas[at], shas["M"], git_dir)
        merged = asyncio.run(at_commit.merges_held(pinned, among, op="code.symbol"))
        entry = lead.changed_entry(out, lead.View(at_commit.FilesAt(), merged))
        return sorted(p["pr_number"] for p in entry["top"])

    assert kept("m1") == [2]
    # the branch forked at base, before m1 merged
    assert kept("bc") == [1]
    walked.clear()
    assert kept("M") == [1, 2, 3]
    # M and m1 are on M's line; bc, off it, and the lost merge are walked
    assert sorted(walked) == sorted([lost, shas["bc"]])
    # an oldest merge the mirror lacks bounds nothing: the whole line is read, and only
    # that merge is walked
    walked.clear()
    assert kept("M", [shas["M"], shas["m1"], lost]) == [2, 3]
    assert walked == [lost]


def test_the_tests_read_at_a_commit_is_the_coverage_ops_largest_limit():
    from server.code.api.models_testing import CodeCoverageClaimInput

    bound = CodeCoverageClaimInput.model_fields["limit"].metadata
    assert lead._TESTS_AT_COMMIT == next(m.le for m in bound if hasattr(m, "le"))


# ------------------------------------------------------------------ the legs


_WHO = {"agent": "a", "user_id": "-"}
_ROWS = [
    {"qualified_name": "A::f", "path": "src/a.cpp", "start_line": 3, "symbol_id": "s1"},
]
_HANG = {op: "hang" for op in ("code.callers", "code.coverage_claim", "code.symbol_history")}


class _Ops:
    """The legs' handlers: each records its query, then answers, raises or hangs."""

    def __init__(self, **behaviour: Any) -> None:
        self.queries: dict[str, Any] = {}
        self.behaviour = behaviour
        self.models = {op: model for op, (model, _h) in lead._ops().items()}

    def __call__(self) -> dict[str, tuple[Any, Any]]:
        real = {
            "code.callers": (CodeCallersOutput, {"edges": [], "seed_symbols": []}),
            "code.coverage_claim": (CodeCoverageClaimOutput, {"verdict": "unknown"}),
            "code.symbol_history": (CodeSymbolHistoryOutput, {}),
        }

        def handler(op: str) -> Any:
            async def run(query: Any) -> Any:
                self.queries[op] = query
                how = self.behaviour.get(op)
                if isinstance(how, BaseException):
                    raise how
                if how == "hang":
                    await asyncio.sleep(30)
                if callable(how):
                    answer = how(query)
                    return await answer if asyncio.iscoroutine(answer) else answer
                out_model, fields = real[op]
                return out_model(**fields)

            return run

        return {op: (self.models[op], handler(op)) for op in real}


def _run_leads(monkeypatch, ops: _Ops, *, wall: float = 5.0, **kw: Any) -> tuple[Any, list[str]]:
    monkeypatch.setattr(lead, "_ops", ops)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: wall)

    async def go() -> tuple[list[dict[str, Any]], list[str]]:
        degradations.begin()
        op_name, rows = kw.pop("op_name", "code.symbol"), kw.pop("rows", _ROWS)
        out = await lead.definition_leads(op_name, "o", "n", rows, started=0, **_WHO, **kw)
        return out.entries, degradations.current()

    return asyncio.run(go())


def test_the_legs_read_the_definition_by_id_as_the_ops_lead_consumer(monkeypatch):
    ops = _Ops()
    out, notes = _run_leads(monkeypatch, ops)
    callers, coverage, history = (
        ops.queries[op] for op in ("code.callers", "code.coverage_claim", "code.symbol_history")
    )
    assert (callers.symbol_id, callers.name, callers.depth) == ("s1", "", 1)
    assert (history.symbol_id, history.name) == ("s1", "")
    assert coverage.symbol == "A::f"
    assert {q.consumer for q in ops.queries.values()} == {"symbol_lead"}
    (entry,) = out
    assert list(entry) == ["symbol", "path", "line", "callers", "tested", "changed_by"]
    assert entry["callers"]["count"] == 0 and entry["tested"]["verdict"] == "unknown"
    assert notes == []


def test_the_legs_at_an_older_commit_check_their_files_and_read_the_most_tests(monkeypatch):
    asked: list[tuple[str, list[str]]] = []

    async def files_at(at, paths, *, op):
        asked.append((op, sorted(paths)))
        return at_commit.FilesAt(absent={"src/later.cpp"})

    async def held(at, commits, *, op):
        asked.append((op, sorted(commits)))
        return set()

    monkeypatch.setattr(lead.at_commit, "files_at", files_at)
    monkeypatch.setattr(lead.at_commit, "merges_held", held)
    edges = [_edge("A::g", "src/b.cpp", 4), _edge("A::h", "src/later.cpp", 9)]
    ops = _Ops(**{"code.callers": lambda q: CodeCallersOutput(edges=edges, seed_symbols=[])})
    (entry,), _ = _run_leads(monkeypatch, ops, pin=_OLD)
    assert ops.queries["code.coverage_claim"].limit == lead._TESTS_AT_COMMIT
    assert entry["at_commit"] == {"sha": _OLD.sha, "head": _OLD.head}
    assert entry["callers"]["count"] == 1 and entry["callers"]["dropped"] == 1
    assert entry["changed_by"]["dropped"] == 0
    assert ("code.callers", ["src/b.cpp", "src/later.cpp"]) in asked
    # at the head itself nothing is checked and the coverage read keeps its default
    asked.clear()
    ops = _Ops()
    (entry,), _ = _run_leads(monkeypatch, ops, pin=_AT_HEAD)
    default = type(ops.queries["code.coverage_claim"])(symbol="A::f").limit
    assert ops.queries["code.coverage_claim"].limit == default
    assert asked == [] and "dropped" not in entry["callers"]
    assert entry["at_commit"] == {"sha": _AT_HEAD.sha, "head": _AT_HEAD.head}


def test_the_history_leg_reads_past_the_newest_prs_that_miss_the_definition(monkeypatch):
    """`prs` counts the window's PRs that touch the definition, so the rows the leg shows
    come from past the newest ones whose diff does not name it."""
    window = [
        {
            "pr_number": 100 - i,
            "title": f"PR {i}",
            "merged_at": "2026-11-01",
            "touches_symbol": "false" if i < 12 else "true",
        }
        for i in range(40)
    ]

    def history(query: Any) -> CodeSymbolHistoryOutput:
        return CodeSymbolHistoryOutput(
            prs=window[: query.limit], summary={"prs_total": 28}, tracker_namespace="t"
        )

    out, _ = _run_leads(monkeypatch, _Ops(**{"code.symbol_history": history}))
    changed = out[0]["changed_by"]
    assert (changed["prs"], changed["level"]) == (28, "function")
    assert [p["pr_number"] for p in changed["top"]] == [88, 87, 86]


def test_the_history_leg_shows_a_pr_from_anywhere_in_the_window_the_op_counts(monkeypatch):
    """The only PR touching the definition is the 80th newest of the op's 120, which the op
    counts in `prs`: `top` shows it, through the op's real input model."""
    from server.code.domain.index.symbol_history import PR_WINDOW

    window = [
        {
            "pr_number": 200 - i,
            "title": f"PR {i}",
            "merged_at": "2026-11-01",
            "touches_symbol": "true" if i == 79 else "false",
        }
        for i in range(PR_WINDOW)
    ]

    def history(query: Any) -> CodeSymbolHistoryOutput:
        return CodeSymbolHistoryOutput(
            prs=window[: query.limit], summary={"prs_total": 1}, tracker_namespace="t"
        )

    out, _ = _run_leads(monkeypatch, _Ops(**{"code.symbol_history": history}))
    changed = out[0]["changed_by"]
    assert changed["prs"] == 1
    assert [p["pr_number"] for p in changed["top"]] == [121]


def test_the_ops_stage_table_holds_each_leg_once_under_its_name(monkeypatch):
    from server.code.app.spans import code_span, current_stage_ms, start_stage_wall

    async def coverage(query: Any) -> CodeCoverageClaimOutput:
        with code_span("coverage_claim.resolve"):
            await asyncio.sleep(0.05)
        return CodeCoverageClaimOutput(verdict="unknown")

    monkeypatch.setattr(lead, "_ops", _Ops(**{"code.coverage_claim": coverage}))
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 5.0)

    async def go() -> dict[str, int]:
        start_stage_wall()
        await lead.definition_leads("code.symbol", "o", "n", _ROWS, started=0, **_WHO)
        return current_stage_ms()

    stages = asyncio.run(go())
    assert "resolve" not in stages and stages["tested"] >= 45


def test_a_leg_past_the_wall_reads_deadline_and_only_a_failed_one_is_listed(monkeypatch):
    """The wall is the call's own budget, so a leg it cut is its budget working: named in
    the entry and the trace, not in `degraded`. A leg that raised is listed."""
    ops = _Ops(**{"code.coverage_claim": RuntimeError("down"), "code.symbol_history": "hang"})
    out, notes = _run_leads(monkeypatch, ops, wall=0.2)
    (entry,) = out
    assert entry["tested"] == {"unread": "failed"}
    assert entry["changed_by"] == {"unread": "deadline"}
    assert notes == ["code.symbol: lead_tested_unread (RuntimeError)"]
    assert lead.unread_of(out) == "tested:failed,changed_by:deadline"


def test_a_failed_leg_is_noted_as_degraded_names_an_error(monkeypatch):
    """A Loom error by its code and message, which are written for callers, and kept out
    of provider health: the leg is a handler's step (`degradations.partial`)."""
    from server.core.errors import BackendUnavailableError
    from server.observability import provider_health

    recorded: list[str] = []
    monkeypatch.setattr(provider_health, "record_failure", lambda p, *a, **k: recorded.append(p))
    ops = _Ops(**{"code.coverage_claim": BackendUnavailableError("ClickHouse is down")})
    out, notes = _run_leads(monkeypatch, ops)
    assert out[0]["tested"] == {"unread": "failed"}
    assert notes == ["code.symbol: lead_tested_unread (BACKEND_UNAVAILABLE: ClickHouse is down)"]
    assert recorded == []


def test_a_leg_with_no_slot_free_reads_busy_even_when_its_op_swallowed_it(monkeypatch):
    def swallowed(query: Any) -> Any:
        # an op that caught the BusyError and answered without the read
        claim = ch._best_effort_var.get()
        assert claim is not None
        claim.refused = True
        return CodeCoverageClaimOutput(verdict="unknown")

    ops = _Ops(**{"code.callers": ch.BusyError("full"), "code.coverage_claim": swallowed})
    out, notes = _run_leads(monkeypatch, ops)
    assert out[0]["callers"] == out[0]["tested"] == {"unread": "busy"}
    assert notes == [
        "code.symbol: lead_callers_unread (busy)",
        "code.symbol: lead_tested_unread (busy)",
    ]


def test_a_leg_the_history_policy_denies_reads_policy_and_is_not_listed(monkeypatch):
    """A deny is the operator's rule working, not a fallback: the entry and the trace name
    it, `degraded` does not."""
    from server.identity.app import policy_gate
    from server.identity.domain.policy_rules import PolicyDecision

    gated: list[tuple[str, dict[str, Any]]] = []

    async def gate(op, identity, raw_args, *, request_id=""):
        gated.append((op.name, identity))
        if op.name == "code.symbol_history":
            denied = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])
            raise policy_gate.PolicyForbiddenError("denied", denied)

    monkeypatch.setattr(policy_gate, "gate", gate)
    out, notes = _run_leads(monkeypatch, _Ops())
    assert {name for name, _ in gated} == {
        "code.callers",
        "code.coverage_claim",
        "code.symbol_history",
    }
    assert all(i["org"] == "o" and i["namespace"] == "n" and i["agent"] == "a" for _, i in gated)
    assert out[0]["changed_by"] == {"unread": "policy"}
    assert "callers" in out[0] and "unread" not in out[0]["callers"]
    assert lead.unread_of(out) == "changed_by:policy" and notes == []


def test_a_leg_is_judged_under_the_labels_of_the_call_that_asked_for_it(monkeypatch):
    """Fails when a lead answer of a request that holds a kept call, the one the
    transport's gate judged, is handed to the gate with another agent, user or session
    than that call's ledger row is filed under, or with another `exposed_as` than the leg
    query's agent and user and `-` for the session: the three a read of the leg's op sent
    directly binds its `breadth_within` leaf to."""
    from server.identity.app import policy_gate

    gated: dict[str, dict[str, Any]] = {}

    async def gate(op, identity, raw_args, *, request_id=""):
        gated[op.name] = identity

    monkeypatch.setattr(policy_gate, "gate", gate)
    monkeypatch.setattr(lead, "_ops", _Ops())
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 5.0)
    labels = {"agent": "bot", "user_id": "u7", "session_id": "s9"}

    async def go() -> None:
        # Bound inside the task, whose context ends with it: a case after this one reads
        # no kept call.
        request_work.begin()
        grep = OPERATIONS_BY_NAME["code.grep"]
        policy_gate.keep_call(
            grep, labels, {}, request_id="r", asked=("o", "n"), exposed_as=("bot", "u7", "s9")
        )
        await lead.definition_leads("code.grep", "o", "n", _ROWS, started=0, **_WHO)

    asyncio.run(go())
    assert request_work.policy_call() is None
    asked = {"org": "o", "namespace": "n", **labels, "exposed_as": ("a", "-", "-")}
    assert gated == dict.fromkeys(_HANG, asked)


def test_the_legs_statements_stop_near_the_wall_outside_caller_shaped_ceilings(monkeypatch):
    seen: dict[str, dict[str, Any]] = {}

    def record(query: Any) -> Any:
        seen["settings"] = ch.statement_settings("SELECT 1", {}, cls="read")
        return CodeCallersOutput(edges=[], seed_symbols=[])

    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", 5.0)
    monkeypatch.setattr(ch.time, "monotonic", ManualClock().monotonic)
    ops = _Ops(**{"code.callers": record})
    with ch.caller_shaped():
        _run_leads(monkeypatch, ops, wall=0.5)
    assert seen["settings"]["max_execution_time"] == 0.75
    assert "read_overflow_mode" not in seen["settings"]


def test_no_time_left_or_a_wall_under_the_floor_starts_no_leg_and_serves_no_block(monkeypatch):
    for wall in (0.0, lead.MIN_LEG_WALL_S - 0.01):
        ops = _Ops()
        out, notes = _run_leads(monkeypatch, ops, wall=wall, op_name="code.grep")
        assert ops.queries == {} and out == [] and notes == [], wall


def test_a_name_past_a_legs_bound_reads_unresolved_and_notes_no_degradation(monkeypatch):
    """code.coverage_claim and code.symbol_history take names of up to 300 characters, as a
    direct call would; code.callers takes any."""
    named = [{"qualified_name": "A::" + "f" * 300, "path": "src/a.cpp", "start_line": 3}]
    ops = _Ops()
    out, notes = _run_leads(monkeypatch, ops, rows=named)
    (entry,) = out
    assert entry["tested"] == entry["changed_by"] == {"unread": "unresolved"}
    assert list(ops.queries) == ["code.callers"] and "unread" not in entry["callers"]
    assert notes == [] and lead.unread_of(out) == "tested:unresolved,changed_by:unresolved"


def test_the_policy_gate_runs_outside_the_lane_and_to_its_end(monkeypatch):
    """The gate may flush the process's queued events (every request's): it takes no
    best-effort slot, keeps the class deadlines, and is not cut at the wall."""
    from server.identity.app import policy_gate

    seen: list[tuple[Any, ...]] = []

    async def gate(op, identity, raw_args, *, request_id=""):
        seen.append(("start", ch._best_effort_var.get(), ch.class_timeout_s("write")))
        await asyncio.sleep(0.3)
        seen.append(("end",))

    monkeypatch.setattr(policy_gate, "gate", gate)
    monkeypatch.setattr(lead, "_ops", _Ops())
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 0.1)

    async def go() -> list[dict[str, Any]]:
        out = await lead.definition_leads("code.symbol", "o", "n", _ROWS, started=0, **_WHO)
        await asyncio.sleep(0.4)
        return out.entries

    (entry,) = asyncio.run(go())
    assert entry["callers"] == entry["tested"] == entry["changed_by"] == {"unread": "deadline"}
    unbounded = ("start", None, settings.ch_timeout_write_s)
    assert seen.count(unbounded) == 3 and seen.count(("end",)) == 3


def test_a_deny_is_the_gates_answer_so_one_after_the_wall_is_never_left_unretrieved(
    monkeypatch,
):
    """The shielded gate may end after the wall cancelled its leg, when nothing awaits it
    (`asyncio.shield` drops its callback once the outer wait is done). The callers gate
    denies after the 0.1 s wall and the history gate inside it: the loop logs nothing,
    the callers leg reads `deadline` and the history leg `policy`."""
    import gc

    from server.identity.app import policy_gate
    from server.identity.domain.policy_rules import PolicyDecision
    from tests.unit.clock_fake import idle_time

    denied = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])

    async def gate(op, identity, raw_args, *, request_id=""):
        if op.name == "code.callers":
            await asyncio.sleep(0.3)
        if op.name in ("code.callers", "code.symbol_history"):
            raise policy_gate.PolicyForbiddenError("denied", denied)

    monkeypatch.setattr(policy_gate, "gate", gate)
    monkeypatch.setattr(lead, "_ops", _Ops())
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 0.1)
    logged: list[dict[str, Any]] = []

    async def go() -> list[dict[str, Any]]:
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: logged.append(ctx))
        out = await lead.definition_leads("code.symbol", "o", "n", _ROWS, started=0, **_WHO)
        await asyncio.sleep(0.5)  # the callers gate ends, after its leg's wall
        gc.collect()
        return out.entries

    with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock(t=100.0)):
        (entry,) = runner.run(go())
    gc.collect()
    assert entry["callers"] == {"unread": "deadline"}
    assert entry["changed_by"] == {"unread": "policy"}
    assert logged == []


def test_a_load_a_leg_starts_for_others_runs_outside_the_lane(monkeypatch):
    """A shared grant read a leg happens to start runs as every joiner's read would: a
    refusal or the wall's short bound would fail the requests that join it."""
    from server.core import grant_cache

    seen: dict[str, tuple[Any, ...]] = {}

    async def load() -> dict[str, Any]:
        seen["load"] = (ch._best_effort_var.get(), ch.class_timeout_s("read"))
        return {}

    async def callers(query: Any) -> Any:
        seen["leg"] = (ch._best_effort_var.get() is not None, ch.class_timeout_s("read"))
        await grant_cache.shared_load({}, ("o", "k"), 0, load)
        return CodeCallersOutput(edges=[], seed_symbols=[])

    monkeypatch.setattr(ch.time, "monotonic", ManualClock().monotonic)
    _run_leads(monkeypatch, _Ops(**{"code.callers": callers}), wall=0.5)
    assert seen["leg"] == (True, 0.75)
    assert seen["load"] == (None, settings.ch_timeout_read_s)


def test_a_cancelled_block_retrieves_a_leg_that_raised(monkeypatch):
    import gc

    ops = _Ops(
        **{
            "code.callers": RuntimeError("down"),
            "code.coverage_claim": "hang",
            "code.symbol_history": "hang",
        }
    )
    monkeypatch.setattr(lead, "_ops", ops)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    lost: list[dict[str, Any]] = []

    async def go() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: lost.append(ctx))
        task = asyncio.ensure_future(
            lead.definition_leads("code.symbol", "o", "n", _ROWS, started=0, **_WHO)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        gc.collect()

    asyncio.run(go())
    assert "code.callers" in ops.queries and lost == []


def test_a_caller_deadline_caps_the_wall(monkeypatch):
    ops = _Ops(**{"code.symbol_history": "hang"})
    out, _ = _run_leads(monkeypatch, ops, wall=60.0, op_name="code.grep", cap_s=0.1)
    assert {q.consumer for q in ops.queries.values()} == {"grep_lead"}
    assert out[0]["changed_by"] == {"unread": "deadline"}


def test_the_wall_is_the_lead_budget_less_the_time_spent_and_the_reserve(monkeypatch):
    """`RESERVE_S` unless the caller names its own, as code.grep does for its lessons read."""
    monkeypatch.setattr(lead.time, "monotonic", lambda: 100.2)
    monkeypatch.setattr(lead.request_work, "age_s", lambda: 0.0)
    monkeypatch.setattr(lead, "effective_budget_ms", lambda op, declared: declared)
    assert lead.wall_s("code.symbol", 100.0) == pytest.approx(0.6 - 0.2 - 0.1)
    assert lead.wall_s("code.grep", 100.0) == pytest.approx(1.0 - 0.2 - 0.1)
    assert lead.wall_s("code.grep", 100.0, reserve=0.4) == pytest.approx(1.0 - 0.2 - 0.4)
    assert lead.wall_s("code.symbol", 99.0) == 0.0


def test_the_wall_starts_from_the_budget_of_the_shape_of_the_call(monkeypatch):
    """Through the real `effective_budget_ms`: a ranked lookup's wall is its 3000 ms budget,
    the uses brief's 1500 ms, and `latency_budget_overrides` scales each."""
    from server.observability.budgets import get_overrides

    monkeypatch.setattr(lead.time, "monotonic", lambda: 100.2)
    monkeypatch.setattr(lead.request_work, "age_s", lambda: 0.0)
    monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)
    monkeypatch.setattr(settings, "latency_budget_overrides", "")
    assert get_overrides().get("code.symbol") is None
    for shape, budget_s in (("lead", 0.6), ("ranked", 3.0), ("uses_brief", 1.5)):
        assert lead.wall_s("code.symbol", 100.0, shape) == pytest.approx(budget_s - 0.3)
    monkeypatch.setattr(settings, "latency_budget_overrides", '{"code.symbol": "2x"}')
    for shape, budget_s in (("lead", 1.2), ("ranked", 6.0), ("uses_brief", 3.0)):
        assert lead.wall_s("code.symbol", 100.0, shape) == pytest.approx(budget_s - 0.3)


# ------------------------------------------------------------------ the wire


def test_the_block_is_first_on_the_wire_and_off_it_when_empty():
    block = [{"symbol": "A::f", "path": "src/a.cpp", "line": 3}]
    assert list(CodeSymbolOutput(definitions=[], lead=block).model_dump())[0] == "lead"
    assert "lead" not in CodeSymbolOutput(definitions=[]).model_dump()
    grep = CodeGrepOutput(matches=[], chunks_matched=0, lead=block)
    assert list(grep.model_dump())[0] == "lead"
    assert "lead" not in CodeGrepOutput(matches=[], chunks_matched=0).model_dump()


def test_the_block_survives_the_mcp_shaping_first_and_whole():
    """An MCP `tools/call` answer goes through `lean_result` and `lean_code`: every key of
    every leg, the flags and the rows included, stays, and the block stays first."""
    from server.transport.lean_results import mcp_op_result

    block = [
        {
            "symbol": "DB::Foo::bar",
            "path": "src/Foo.cpp",
            "line": 10,
            "callers": {
                "count": 2,
                "files": 1,
                "through_overrides": 1,
                "dispatch": ["DB::IFoo::bar"],
                "top": [
                    {"path": "src/a.cpp", "line": 3, "caller": "DB::a", "via_override": "x"},
                    {"path": "src/a.cpp", "line": 9, "caller": "DB::b", "via": "registration"},
                ],
                "truncated": True,
                "epistemic": "lower_bound",
            },
            "tested": {
                "verdict": "covered",
                "tests": 3,
                "strongest_tier": "exact_scoped",
                "measured": "executed",
                "top": [{"test_path": "tests/queries/0_stateless/00001_a.sql", "tier": "exact"}],
            },
            "changed_by": {
                "prs": 2,
                "level": "function",
                "fixes": 1,
                "reverts": 1,
                "top": [
                    {
                        "pr_number": 7,
                        "title": "Fix bar",
                        "merged_at": "2026-11-01",
                        "touches_symbol": "true",
                        "is_fix": True,
                        "is_revert": True,
                    }
                ],
            },
        }
    ]
    payloads = {
        "code.symbol": CodeSymbolOutput(definitions=[], lead=block),
        "code.grep": CodeGrepOutput(matches=[], chunks_matched=0, lead=block),
    }
    for op, payload in payloads.items():
        out = mcp_op_result(op, payload.model_dump(mode="json"), {"name": "DB::Foo::bar"}, None)
        assert next(iter(out)) == "lead" and out["lead"] == block, op


# ------------------------------------------------------------------ the handlers


_DEF = {
    "symbol_id": "f1",
    "qualified_name": "DB::Foo::bar",
    "name": "bar",
    "signature": "void bar(int)",
    "path": "src/Foo.cpp",
    "start_line": 10,
    "end_line": 20,
    "tier": "treesitter",
    "kind": "method",
}


class _Repo:
    async def symbols_by_name(self, org, ns, name, limit=10):
        return [dict(_DEF)]

    async def symbols_by_ids(self, org, ns, ids):
        return [dict(_DEF)] if "f1" in ids else []

    async def symbols_fuzzy(self, org, ns, needle, *, limit=25):
        return []

    async def functions_for_paths(self, org, ns, paths, *, limit=400, **_kw):
        return [dict(_DEF)] if "src/Foo.cpp" in paths else []

    async def grep_chunks(self, org, ns, pattern, **kw):
        return []

    async def all_state(self, org, ns):
        return {}

    async def chunk_hashes_for_symbols(self, org, ns, ids, **_kw):
        return {}

    async def symbol_stats(self, org, ns, ids, **_kw):
        return {}

    async def edges_for_symbols(self, org, ns, ids, **_kw):
        return []

    async def test_map_for(self, org, ns, paths, **_kw):
        return []

    async def test_files_calling(self, org, ns, names, **_kw):
        return []

    async def call_misses_for_names(self, org, ns, names):
        return {}

    async def live_call_misses_for_names(self, org, ns, names, **_kw):
        return {}


@pytest.fixture
def _intel_on(monkeypatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


_LEGS = {
    "callers": {"count": 2, "top": []},
    "tested": {"verdict": "covered", "tests": 1, "top": []},
    "changed_by": {"prs": 0, "level": "file", "top": []},
}
_LED = {"symbol": "DB::Foo::bar", "path": "src/Foo.cpp", "line": 10, **_LEGS}


def _recorder(seen: list[dict[str, Any]]) -> Any:
    async def leads(
        op_name,
        org,
        ns,
        rows,
        *,
        indexed=None,
        agent,
        user_id,
        started,
        cap_s=math.inf,
        shape=lead.LEAD_SHAPE,
        reserve=lead.RESERVE_S,
        pin=None,
        across=None,
    ):
        seen.append(
            {
                "op": op_name,
                "rows": [r["qualified_name"] for r in rows],
                "who": (agent, user_id),
                "cap_s": cap_s,
                "shape": shape,
                "reserve": reserve,
                "pin": pin,
            }
        )
        first = rows[0]
        entry = {
            "symbol": first["qualified_name"],
            "path": first["path"],
            "line": first["start_line"],
            **_LEGS,
        }
        return lead.Block([entry], ran=True)

    return leads


class _TwoRepo(_Repo):
    """Two definitions of the name, the second in another file and called more."""

    _OTHER = dict(_DEF, symbol_id="f2", path="src/Foo2.cpp", start_line=30, end_line=40)

    async def symbols_by_name(self, org, ns, name, limit=10):
        return [dict(_DEF), dict(self._OTHER)]

    async def symbols_by_ids(self, org, ns, ids):
        return [dict(r) for r in (_DEF, self._OTHER) if r["symbol_id"] in ids]

    async def functions_for_paths(self, org, ns, paths, *, limit=400, **_kw):
        return [dict(r) for r in (_DEF, self._OTHER) if r["path"] in paths]

    async def symbol_stats(self, org, ns, ids, **_kw):
        fan_in = {"f1": 1, "f2": 9}
        return {
            sid: {"qualified_name": "DB::Foo::bar", "fan_in_nontest": fan_in[sid]}
            for sid in ids
            if sid in fan_in
        }


def _symbol(
    monkeypatch,
    *,
    edit: bool = False,
    repo: Any = None,
    traces: list[dict[str, Any]] | None = None,
    real_leads: bool = False,
    clock: ManualClock | None = None,
    **fields: Any,
) -> tuple[Any, list[Any], str]:
    """code.symbol (or, with `edit`, code.edit_context) through its handler: (the answer,
    the blocks `_recorder` saw unless `real_leads`, the shape it is priced by). With
    `clock`, the loop runs on it (`idle_time`)."""
    from server.code.api.models_symbol import CodeEditContextInput, CodeSymbolInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h
    from server.observability.budget_shape import current_budget_shape

    seen: list[dict[str, Any]] = []

    async def body(r, org, ns, sym):
        return f"<body {sym['symbol_id']}>"

    if not real_leads:
        monkeypatch.setattr(lead, "definition_leads", _recorder(seen))

    async def go() -> tuple[Any, str]:
        with (
            patch.object(h, "CodeRepo", return_value=repo or _Repo()),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(
                h,
                "schedule_code_trace",
                new=lambda **k: None if traces is None else traces.append(k),
            ),
        ):
            if edit:
                out = await h.handle_code_edit_context(
                    CodeEditContextInput(include_lessons=False, **fields)
                )
            else:
                out = await h.handle_code_symbol(
                    CodeSymbolInput(
                        include_history=False,
                        include_examples=False,
                        include_lessons=False,
                        **fields,
                    )
                )
            return out, current_budget_shape()

    if clock is None:
        out, shape = asyncio.run(go())
    else:
        from tests.unit.clock_fake import idle_time

        with asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
            out, shape = runner.run(go())
    return out, seen, shape


@pytest.mark.usefixtures("_intel_on")
def test_code_symbol_leads_by_default_and_prices_the_lead_shape(monkeypatch):
    out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar", agent="ag", user_id="u")
    assert [(s["op"], s["rows"], s["who"]) for s in seen] == [
        ("code.symbol", ["DB::Foo::bar"], ("ag", "u"))
    ]
    dump = out.model_dump()
    assert list(dump)[0] == "lead"
    assert dump["lead"] == [_LED]
    assert shape == lead.LEAD_SHAPE == seen[0]["shape"]


@pytest.mark.usefixtures("_intel_on")
def test_the_legs_run_under_the_shape_of_the_call_its_request_is_priced_by(monkeypatch):
    for fields, expected in (
        ({"near_paths": ["src/Foo.cpp"]}, "ranked"),
        ({"pr_number": 7}, "ranked"),
        ({"uses_brief": True}, "uses_brief"),
        ({"uses_brief": True, "token_budget": 1}, "uses_brief"),
    ):
        _out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar", **fields)
        assert (seen[0]["shape"], shape) == (expected, expected), fields


@pytest.mark.usefixtures("_intel_on")
def test_lead_false_and_the_edit_read_run_no_leg(monkeypatch):
    traces: list[dict[str, Any]] = []
    out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar", lead=False, traces=traces)
    assert seen == [] and "lead" not in out.model_dump() and shape == ""
    assert traces[-1]["args"]["lead"] is False
    _symbol(monkeypatch, name="DB::Foo::bar", traces=traces)
    assert "lead" not in traces[-1]["args"]
    out, seen, _ = _symbol(monkeypatch, edit=True, name="DB::Foo::bar")
    assert seen == [] and "lead" not in out.model_dump()


@pytest.mark.usefixtures("_intel_on")
def test_code_symbol_serves_every_leg_beside_its_other_blocks(monkeypatch):
    for fields in ({"neighbours": True}, {"uses_brief": True}):
        out, seen, _ = _symbol(monkeypatch, name="DB::Foo::bar", **fields)
        assert len(seen) == 1 and out.model_dump()["lead"] == [_LED], fields


@pytest.mark.usefixtures("_intel_on")
def test_a_handler_that_fails_before_its_joins_cancels_the_lead_task(monkeypatch):
    """`_SymbolLegs.cancel()` reaps the lead task when a read beside it raises, so its legs
    do not run on after the request has failed."""
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    seen: list[str] = []

    async def leads(*_a: Any, **_k: Any) -> Any:
        seen.append("started")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise
        return lead.Block([], ran=False)

    async def rank(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("fan-in read failed")

    async def body(*_a: Any) -> str:
        return "<body>"

    monkeypatch.setattr(lead, "definition_leads", leads)
    monkeypatch.setattr(h, "_rank_by_fan_in", rank)

    async def go() -> list[str]:
        with (
            patch.object(h, "CodeRepo", return_value=_Repo()),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
            pytest.raises(RuntimeError, match="fan-in"),
        ):
            await h.handle_code_symbol(CodeSymbolInput(name="DB::Foo::bar", include_lessons=False))
        await asyncio.sleep(0)  # the cancellation lands; without it the task sleeps on
        return list(seen)

    assert asyncio.run(go()) == ["started", "cancelled"]


@pytest.mark.usefixtures("_intel_on")
def test_a_token_budget_the_block_does_not_fit_withholds_it(monkeypatch):
    whole, _, _ = _symbol(monkeypatch, name="DB::Foo::bar", lead=False)
    block, defs = estimate_json_tokens([_LED]), whole.tokens_returned
    # room for the definition but not for the block beside it: the definition is served
    # whole and the block withheld, though its legs ran
    out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar", token_budget=defs + block - 1)
    assert len(seen) == 1 and "lead" not in out.model_dump() and shape == lead.LEAD_SHAPE
    assert [d.body for d in out.definitions] == [d.body for d in whole.definitions]
    out, _, shape = _symbol(monkeypatch, name="DB::Foo::bar", token_budget=defs + block)
    assert out.model_dump()["lead"] == [_LED] and out.tokens_returned <= defs + block


@pytest.mark.usefixtures("_intel_on")
@pytest.mark.parametrize("sort_by", ["score", "fan_in"])
def test_every_budget_serves_the_definitions_lead_false_serves(monkeypatch, sort_by):
    """The block is fitted after the definitions, so it never takes a definition's place:
    whether its definition comes first or, sorted by fan-in, second, each budget serves the
    definitions (and their bodies) `lead: false` serves, and the block only beside them."""
    kw: dict[str, Any] = {"name": "DB::Foo::bar", "sort_by": sort_by, "repo": _TwoRepo()}
    whole, _, _ = _symbol(monkeypatch, lead=False, **kw)
    first = ["src/Foo2.cpp", "src/Foo.cpp"] if sort_by == "fan_in" else ["src/Foo.cpp"]
    assert [d.path for d in whole.definitions][: len(first)] == first
    assert len(whole.definitions) == 2
    block = estimate_json_tokens([_LED])
    led_at = []
    for budget in range(40, whole.tokens_returned + block + 40, 25):
        plain, _, _ = _symbol(monkeypatch, lead=False, token_budget=budget, **kw)
        out, _, _ = _symbol(monkeypatch, token_budget=budget, **kw)
        assert [(d.path, d.body) for d in out.definitions] == [
            (d.path, d.body) for d in plain.definitions
        ], budget
        if out.lead:
            led_at.append(budget)
            assert out.tokens_returned <= budget
    assert led_at and led_at[-1] >= whole.tokens_returned + block


@pytest.mark.usefixtures("_intel_on")
@pytest.mark.parametrize("sort_by", ["score", "fan_in"])
def test_the_registrations_of_a_definition_are_not_shown_beside_another(monkeypatch, sort_by):
    """They are read for the first definition found; sorted by fan-in it is served second."""

    class _Registered(_TwoRepo):
        async def registrations_of(self, org, ns, symbols, roles, first):
            row = {"key": "ops[]", "role": "table", "container": "ops", "receiver": ""}
            return [{**row, "path": p, "line": 9, "symbol": f"{p}::DB::Foo::bar"} for p in first]

    monkeypatch.setattr(registrations, "repo_for_namespace", lambda org, ns: None)
    out, _, _ = _symbol(monkeypatch, name="DB::Foo::bar", sort_by=sort_by, repo=_Registered())
    texts = [r["text"] for r in out.model_dump().get("registrations", ())]
    assert texts == (["registered in `ops` at `src/Foo.cpp:9`"] if sort_by == "score" else [])


@pytest.mark.usefixtures("_intel_on")
def test_a_block_whose_definition_min_fan_in_leaves_out_is_neither_waited_for_nor_priced(
    monkeypatch,
):
    """The first reachable definition (fan-in 1) is filtered out and the other (fan-in 9)
    served: the block, whose legs hang, is cancelled rather than run to its wall, and the
    call keeps the base price."""
    monkeypatch.setattr(lead, "_ops", _Ops(**_HANG))
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 2.0)
    leads = lead.definition_leads
    ended: list[str] = []

    async def watched(*a: Any, **k: Any) -> Any:
        try:
            block = await leads(*a, **k)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        ended.append("ran to its wall")
        return block

    monkeypatch.setattr(lead, "definition_leads", watched)
    out, _seen, shape = _symbol(
        monkeypatch, repo=_TwoRepo(), real_leads=True, name="DB::Foo::bar", min_fan_in=5
    )
    assert [d.path for d in out.definitions] == ["src/Foo2.cpp"]
    assert "lead" not in out.model_dump() and shape == "" and ended == ["cancelled"]


@pytest.mark.usefixtures("_intel_on")
def test_a_lookup_whose_legs_did_not_run_is_priced_as_without_the_block(monkeypatch):
    """`lead: false`, which the plugins send, and a wall under the floor price a lookup as
    the op does without the block: `ranked` by the change at hand, `uses_brief` only when
    the brief is served, the base budget for a brief `token_budget` withholds."""
    monkeypatch.setattr(lead, "_ops", _Ops())
    monkeypatch.setattr(
        lead, "wall_s", lambda op, started, shape, reserve: lead.MIN_LEG_WALL_S - 0.01
    )
    for fields, expected in (
        ({}, ""),
        ({"near_paths": ["src/Foo.cpp"]}, "ranked"),
        ({"pr_number": 7}, "ranked"),
        ({"uses_brief": True}, "uses_brief"),
        ({"uses_brief": True, "token_budget": 1}, ""),
    ):
        for off in ({"lead": False}, {}):
            out, _seen, shape = _symbol(
                monkeypatch, real_leads=True, name="DB::Foo::bar", **fields, **off
            )
            assert ("lead" in out.model_dump(), shape) == (False, expected), (fields, off)


# ------------------------------------------------------------------ the lane


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.column_names = tuple(rows[0]) if rows else ()
        self.result_rows = [tuple(r.values()) for r in rows]


class _Driver:
    """The driver under a real `CHClient`: each statement takes a few ms and answers
    `rows(sql)`. It records each statement, whether it ran in a best-effort block, and the
    most of the lead's slots held while one ran."""

    def __init__(self, rows: Any) -> None:
        self.rows = rows
        self.seen: list[tuple[str, bool]] = []
        self.peak = 0
        self.delay = 0.005

    async def query(self, sql: str, parameters: Any = None, settings: Any = None, **_k: Any):
        self.seen.append((" ".join(sql.split()), ch._best_effort_var.get() is not None))
        self.peak = max(self.peak, lead._slots().in_use)
        await asyncio.sleep(self.delay)
        return _Result([dict(r) for r in self.rows(sql)])

    async def command(self, sql: str, parameters: Any = None, settings: Any = None, **_k: Any):
        await self.query(sql)

    async def insert(self, *_a: Any, **_k: Any) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture
def real_client(monkeypatch, _intel_on):
    """Installs a real CHClient over a `_Driver` as the process's client, with the default
    pool and a fresh lead lane and schema caches."""
    from server.core.schema import status

    monkeypatch.setattr(settings, "ch_pool_maxsize", 64)
    lead._slots.cache_clear()
    status.reset_cache()

    def install(rows: Any) -> _Driver:
        driver = _Driver(rows)
        client = ch.CHClient()
        client._client = driver
        monkeypatch.setattr(ch, "_ch", client)
        return driver

    yield install
    lead._slots.cache_clear()
    status.reset_cache()


def _resolved_only(sql: str) -> list[dict[str, Any]]:
    """An index that resolves `_DEF` and holds no caller, test or PR of it. A read of
    `code_symbols` answers its row, also when a subquery takes its keys from a side table
    (`symbols_by_name`, `symbols_by_ids`); a read of a side table alone answers the key."""
    if "FROM loom.code_symbols" in sql and "count(" not in sql:
        return [_DEF]
    if re.search(r"FROM loom\.code_symbol_(ids|names)\b", sql):
        return [{"tier": "treesitter", "qualified_name": _DEF["qualified_name"], "symbol_id": "f1"}]
    return []


def _unread_of_calls(n: int, *, keep: bool = False) -> list[Any]:
    """`n` code.symbol blocks for `_DEF` at once, each one's `unread_of` (or, with `keep`,
    each block)."""
    one = functools.partial(
        lead.definition_leads, "code.symbol", "o", "n", [_DEF], started=0, **_WHO
    )

    async def go() -> list[Any]:
        return list(await asyncio.gather(*(one() for _ in range(n))))

    blocks = [block.entries for block in asyncio.run(go())]
    return blocks if keep else [lead.unread_of(block) for block in blocks]


def test_one_calls_legs_hold_half_the_lane_so_two_calls_fit(monkeypatch, real_client):
    """Over the real leg handlers: one call's legs gather more reads at once than half the
    lane (9 for a definition with no callers, tests or PRs), so past `call_slots()` they
    wait for their own call's slots, and two calls at once both answer: `busy` means other
    calls hold the lane."""
    driver = real_client(_resolved_only)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    assert _unread_of_calls(1) == [""]
    assert driver.peak == lead.call_slots() == 4
    driver.peak = 0
    assert _unread_of_calls(2) == ["", ""]
    assert driver.peak <= lead.lead_slots() == 8
    # uncapped, in a lane wide enough, one call alone holds more than half the default lane
    monkeypatch.setattr(settings, "ch_pool_maxsize", 800)
    monkeypatch.setattr(lead, "call_slots", lambda: 100)
    lead._slots.cache_clear()
    driver.peak = 0
    assert _unread_of_calls(1) == [""]
    assert driver.peak > 4


def test_reads_every_request_keeps_run_outside_a_full_lane(monkeypatch, real_client):
    """With the lane full, a leg's reads still run the schema guard's ledger refresh, the
    namespace probes (the constructor probe's state read, its claim read and its
    stale-marks read), the tracker-link snapshot refresh and the tracker registry refresh,
    outside the lane: a refusal is never kept as every request's answer (an idle guard, a
    namespace held on the dispatch heuristics, an empty snapshot)."""
    from server.code.app.symbol import coverage as symbol_coverage
    from server.code.app.symbol import dispatch
    from server.code.store.index import CodeRepo
    from server.core import ch_schema_guard
    from server.core.schema import status
    from server.tracker.app import binding, registry_sources
    from server.tracker.domain import sources

    ledger = [{"filename": f} for f in status.repo_migrations()]
    ctor = {"state_key": "scip_ctor_calls", "state_value": "1", "detail": "", "updated_at": None}
    source = {"org": "o", "name": "qa", "host": "tracker.invalid", "database": "qa"}

    def rows(sql: str) -> list[dict[str, Any]]:
        if "loom._migrations" in sql:
            return ledger
        if "SELECT 1 AS one" in sql:
            return [{"one": 1}]
        if "state_value != ''" in sql:
            return []  # the marks read: no file is marked stale
        if "FROM loom.code_index_state" in sql and "state_key IN" not in sql:
            return [ctor]
        if "FROM loom.qa_sources" in sql:
            return [source]
        return []

    driver = real_client(rows)
    monkeypatch.setattr(binding, "_OVERRIDES_AT", -math.inf)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "_LOADED_AT", 0.0)
    monkeypatch.setattr(sources, "_registered", [])
    full = ch.BestEffortClaim(ch.BestEffortSlots(limit=0), asyncio.Semaphore(1))

    async def go() -> tuple[bool, tuple[bool, bool]]:
        with ch.best_effort(full):
            with pytest.raises(ch.BusyError):
                await CodeRepo().symbols_by_ids("o", "n", ["f1"])
            await binding.refresh_overrides()
            assert [s.name for s in await registry_sources.refresh_db_sources()] == ["qa"]
            repo = CodeRepo()
            return (
                await dispatch._namespace_has_override_edges(repo, "o", "n"),
                await symbol_coverage._ctor_edge_coverage(repo, "o", "n"),
            )

    has_overrides, (scip_ctor, _) = asyncio.run(go())
    assert has_overrides and scip_ctor
    assert status._cache["value"]["pending"] == [] and "error" not in status._cache["value"]
    assert ch_schema_guard._schema_guard["at"] is not None
    assert binding._OVERRIDES_AT > -math.inf and registry_sources._LOADED_AT > 0
    assert len(driver.seen) == 7 and not any(in_lane for _sql, in_lane in driver.seen)


def test_no_refused_lane_statement_is_kept_by_a_cache_every_request_reads(monkeypatch, real_client):
    """Refuse each of one call's lane statements in turn: the leg that sent it reads busy,
    and every process-wide cache holds what it holds after a call with no refusal, or
    nothing, so the next request reads again rather than taking the refusal as its
    answer."""
    from server.code.app import coverage as code_coverage
    from server.core import ch_schema_guard, ttl_cache
    from server.core.schema import status
    from server.tracker.app import binding

    ledger = [{"filename": f} for f in status.repo_migrations()]
    ctor = {"state_key": "scip_ctor_calls", "state_value": "1", "detail": "", "updated_at": None}

    control = {"path": "tests/queries/0_stateless/00001_c.sql", "chunks": 1, "first_line": 1}

    def rows(sql: str) -> list[dict[str, Any]]:
        # the probes and the coverage positive control answer yes, so a refusal kept as
        # their answer (no) would show
        if "loom._migrations" in sql:
            return ledger
        if "SELECT 1 AS one" in sql:
            return [{"one": 1}]
        if "FROM loom.code_index_state" in sql and "state_key IN" not in sql:
            return [ctor]
        if "count() OVER () AS total" in sql:  # a grep_files read: the control's
            return [{**control, "total": 1}]
        return _resolved_only(sql)

    driver = real_client(rows)
    driver.delay = 0.0
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    monkeypatch.setattr(settings, "code_coverage_control_symbol", _DEF["qualified_name"])
    monkeypatch.setattr(binding, "_OVERRIDES_AT", -math.inf)
    refuse = {"at": 0, "count": 0}
    hold = ch.CHClient._hold_best_effort

    async def refusing(self: Any, op_name: str, key: str) -> Any:
        claim = ch._best_effort_var.get()
        if claim is not None:
            refuse["count"] += 1
            if refuse["count"] == refuse["at"]:
                claim.refused = True
                raise ch.BusyError("refused")
        return await hold(self, op_name, key)

    monkeypatch.setattr(ch.CHClient, "_hold_best_effort", refusing)

    def reset() -> None:
        ttl_cache.clear_all()
        status.reset_cache()
        code_coverage.reset_control_cache()
        binding._OVERRIDES_AT = -math.inf

    def kept_after(at: int) -> tuple[str, dict[str, Any]]:
        reset()
        refuse.update(at=at, count=0)
        (unread,) = _unread_of_calls(1)
        control = code_coverage._control_cache
        kept = {
            f"ttl{i}:{key}": entry.value
            for i, cache in enumerate(ttl_cache._CACHES)
            if cache is not control
            for key, entry in cache._items.items()
        }
        # the control's third field is its read's start, which differs between calls
        kept |= {f"control:{k}": e.value[:2] for k, e in control._items.items()}
        if status._cache["value"] is not None:
            kept["status"] = status._cache["value"]
        if ch_schema_guard._schema_guard["at"] is not None:
            kept["guard"] = ch_schema_guard._schema_guard["tables"]
        if binding._OVERRIDES_AT > -math.inf:
            kept["overrides"] = (binding._OVERRIDES, binding._BRANCH_OF)
        return unread, kept

    try:
        unread, clean = kept_after(0)
        statements = refuse["count"]
        assert unread == "" and statements > 20
        assert {"status", "guard", "overrides"} <= set(clean)
        assert clean["control:('o', 'n')"] == (True, _DEF["qualified_name"])
        for at in range(1, statements + 1):
            unread, kept = kept_after(at)
            # the refused leg reads busy, its op's handler having swallowed the refusal or
            # not, and the other two answer
            assert re.fullmatch(r"(callers|tested|changed_by):busy", unread), (at, unread)
            assert {k: v for k, v in kept.items() if clean.get(k) != v} == {}, at
    finally:
        reset()


def test_the_tracker_gate_reads_its_grant_outside_a_full_lane(monkeypatch, real_client, caplog):
    """Auth on, a restricted tracker namespace bound: the history leg's binding gate reads
    the directory and the caller's grant inside its leg's lane. Like the policy gate, those
    authorization reads hold ordinary slots: a full lane refuses neither, nothing is logged,
    and the caller who holds the grant reads the tracker."""
    import logging

    import server.identity.app.namespace_classification as nc
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.schema import status
    from server.operations.base import Role
    from server.tracker.app import binding

    ledger = [{"filename": f} for f in status.repo_migrations()]

    def rows(sql: str) -> list[dict[str, Any]]:
        if "loom._migrations" in sql:
            return ledger
        if "FROM loom.namespaces FINAL" in sql and "'restricted'" in sql:
            return [{"namespace": "tracker-priv", "restricted": True, "closed": False}]
        if "FROM loom.namespace_grants" in sql:
            return [{"role": "viewer"}]
        return []

    driver = real_client(rows)
    _bind_restricted_tracker(monkeypatch)
    monkeypatch.setattr(nc, "_cache", {})
    full = ch.BestEffortClaim(ch.BestEffortSlots(limit=0), asyncio.Semaphore(1))

    async def go() -> str:
        with ch.best_effort(full):
            return await binding.authorized_tracker_namespace("o", "n", hides_answer=False)

    set_current_auth(
        AuthInfo(
            subject="alice@x",
            org="o",
            namespaces=("n", "tracker-priv"),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with caplog.at_level(logging.WARNING):
            got = asyncio.run(go())
    finally:
        set_current_auth(None)
    statements = [sql for sql, _in_lane in driver.seen]
    assert any("FROM loom.namespace_grants" in sql for sql in statements), statements
    assert not any(in_lane for _sql, in_lane in driver.seen)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert got == "tracker-priv"


def test_the_tested_leg_counts_the_tests_code_coverage_claim_counts(monkeypatch, real_client):
    """15 mapped test files: the leg asks at the op's default limit, so its `tests` is the
    op's `tests_total`, not the 9 rows three times a limit of 3 would read."""
    from server.code.api.models_testing import CodeCoverageClaimInput
    from server.code.app.coverage import handle_code_coverage_claim

    mapped = [
        {
            "src_path": _DEF["path"],
            "test_path": f"tests/queries/0_stateless/{i:05}_t.sql",
            "method": "include_graph",
            "confidence": 0.9,
            "evidence": "",
        }
        for i in range(15)
    ]
    # only the evidence-class read: the measured-coverage read is not capped by `limit`
    driver = real_client(
        lambda sql: mapped if "method != 'coverage'" in sql else _resolved_only(sql)
    )
    answer = driver.query

    async def limited(sql: str, parameters: Any = None, settings: Any = None, **k: Any) -> Any:
        out = await answer(sql, parameters, settings, **k)
        out.result_rows = out.result_rows[: (parameters or {}).get("limit", len(out.result_rows))]
        return out

    driver.query = limited  # the statement's LIMIT, as ClickHouse applies it
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    (leg,) = _unread_of_calls(1, keep=True)
    claim = asyncio.run(
        handle_code_coverage_claim(
            CodeCoverageClaimInput(org="o", namespace="n", symbol=_DEF["qualified_name"])
        )
    )
    assert claim.tests_total == 15
    assert leg[0]["tested"]["tests"] == claim.tests_total
    assert leg[0]["tested"]["strongest_tier"] == claim.strongest_tier


def test_the_callers_leg_names_no_repository_group_it_did_not_search(monkeypatch, real_client):
    """In a namespace a group holds, code.callers of a definition serving a route names
    the group it did not search. The callers leg runs no such check: its compact entry
    carries no cause that would name the group. No facet read goes out on the legs'
    claim, and the leg's answer keeps the walk's envelope."""
    from server.code.app import cross_repo
    from server.code.app.symbol import handle_code_callers

    async def searchable(org: str, ns: str) -> list[str]:
        return ["orders"]

    route = {"path": _DEF["path"], "facet_kind": "http_route", "name": "GET /v1/foo", "line": 12}
    driver = real_client(
        lambda sql: [route] if "FROM loom.code_test_facets" in sql else _resolved_only(sql)
    )
    monkeypatch.setattr(cross_repo, "_searchable", searchable)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    handlers = lead._ops()
    model, callers = handlers["code.callers"]
    answers: list[CodeCallersOutput] = []

    async def recorded(query: CodeCallersInput) -> CodeCallersOutput:
        answers.append(await callers(query))
        return answers[-1]

    monkeypatch.setattr(lead, "_ops", lambda: {**handlers, "code.callers": (model, recorded)})

    def facet_reads() -> list[str]:
        return [sql for sql, _lane in driver.seen if "'http_route'" in sql]

    direct = asyncio.run(handle_code_callers(CodeCallersInput(name=_DEF["qualified_name"])))
    *walk_causes, not_searched = direct.causes
    assert not_searched == "cross_repo_not_searched:orders" and facet_reads()
    driver.seen.clear()
    (leg,) = _unread_of_calls(1, keep=True)
    (out,) = answers
    assert out.causes == walk_causes and out.cross_repo is None
    assert leg[0]["callers"]["epistemic"] == out.epistemic
    assert facet_reads() == []


# ------------------------------------------------------------------ as the caller

_PRS = [
    {
        "pr_number": n,
        "title": f"Change {n}",
        "author": "dev",
        "merged_at": f"2026-11-{n}T00:00:00",
        "files": [_DEF["path"]],
        "body_excerpt": "",
        "linked_issues": [],
        "is_revert": False,
    }
    for n in (12, 11)
]


def _bind_restricted_tracker(monkeypatch) -> None:
    """Code namespace `n` of org `o` bound to the restricted tracker namespace
    `tracker-priv`, with a fresh override snapshot."""
    import json

    from server.tracker.app import binding
    from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

    monkeypatch.setattr(binding, "_OVERRIDES_AT", -math.inf)
    repo = "ClickHouse/example-private"
    monkeypatch.setattr(settings, "tracker_code_namespace_bindings_json", '{"n": "tracker-priv"}')
    monkeypatch.setattr(
        settings, "code_repos_json", json.dumps([{"org": "o", "namespace": "n", "repo": repo}])
    )
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json({repo: "tracker-priv"}, restricted="tracker-priv", org="o"),
    )
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())


@pytest.mark.parametrize("reads_tracker", [False, True])
def test_through_code_symbol_the_history_leg_reads_a_restricted_tracker_only_as_its_reader(
    monkeypatch, real_client, reads_tracker
):
    """Auth on: the legs run as the caller, so the history leg passes the restricted
    tracker's own gate on the tracker namespace. A caller who may not read it gets no
    tracker read and nothing of its answer: the PRs at file level, none marked as
    naming the definition."""
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.tracker.app import source as tracker_app_source

    real_client(lambda sql: _PRS if "FROM loom.code_pr_history" in sql else _resolved_only(sql))
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    _bind_restricted_tracker(monkeypatch)
    asked: list[tuple[str, str]] = []

    async def check_authorized(auth, required_role=Role.VIEWER, *, org, namespace, **_k):
        asked.append((auth.subject, namespace))
        if namespace not in auth.namespaces:
            raise PermissionError("not granted")

    monkeypatch.setattr(authz, "check_authorized", check_authorized)
    read: list[str] = []

    class _Tracker:
        cfg = None

        async def prs_facts(self, org, ns, numbers, names=()):
            read.append(ns)
            return {11: {"matched_symbols": [_DEF["qualified_name"]]}}

        async def open_issues_naming(self, org, ns, frames, limit=5):
            return []

    monkeypatch.setattr(tracker_app_source, "tracker_source", lambda org, ns: _Tracker())
    names = ("n", "tracker-priv") if reads_tracker else ("n",)
    set_current_auth(
        AuthInfo(
            subject="alice@x",
            org="o",
            namespaces=names,
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        out, _seen, _shape = _symbol(monkeypatch, real_leads=True, name="DB::Foo::bar")
    finally:
        set_current_auth(None)
    changed = out.lead[0]["changed_by"]
    assert ("alice@x", "tracker-priv") in asked
    if reads_tracker:
        assert read == ["tracker-priv"] and changed["level"] == "function"
        assert [(p["pr_number"], p.get("touches_symbol")) for p in changed["top"]] == [
            (11, "true"),
            (12, None),
        ]
    else:
        assert read == [] and changed["level"] == "file"
        assert [(p["pr_number"], p.get("touches_symbol")) for p in changed["top"]] == [
            (12, None),
            (11, None),
        ]


def test_through_code_symbol_a_narrowed_token_gets_from_no_leg_what_its_op_refuses(
    monkeypatch, real_client
):
    """Auth on, a token pinned to one user: each leg sends a query its op's transport
    admits for that token at code.symbol's role, as that user, and no leg reads a memory
    (code.callers leaves its lessons out for this token)."""
    import contextvars

    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    driver = real_client(_resolved_only)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 30.0)
    handlers = lead._ops()
    sent: dict[str, Any] = {}

    def recorded(op: str, handler: Any) -> Any:
        async def run(query: Any) -> Any:
            sent[op] = query
            return await handler(query)

        return run

    monkeypatch.setattr(
        lead, "_ops", lambda: {op: (m, recorded(op, h)) for op, (m, h) in handlers.items()}
    )
    auth = AuthInfo(
        subject="alice@x",
        org="o",
        namespaces=("n",),
        roles=(Role.VIEWER,),
        is_service_account=False,
        read_scope="own_user",
        read_user_id="u1",
    )
    set_current_auth(auth)
    try:
        out, _seen, _shape = _symbol(
            monkeypatch, real_leads=True, name="DB::Foo::bar", user_id="u1"
        )
    finally:
        set_current_auth(None)
    assert set(sent) == {op for op, _fields, _compact in lead.LEGS.values()}
    role = OPERATIONS_BY_NAME["code.symbol"].required_role
    for op, query in sent.items():
        assert OPERATIONS_BY_NAME[op].required_role == role, op
        admitted = contextvars.copy_context().run(
            gates.read_scope, OPERATIONS_BY_NAME[op], auth, query
        )
        assert query.user_id == admitted.user_id == "u1", op
    assert all("unread" not in out.lead[0][leg] for leg in lead.LEGS)
    assert not any("loom.memor" in sql for sql, _in_lane in driver.seen)


def _grep(monkeypatch, **fields: Any) -> tuple[Any, list[dict[str, Any]], str]:
    """code.grep through its handler over the scan fixture, with two enclosing bodies of
    the match: the first one holds it, the second one is the definition it names."""
    from server.code.app import grep
    from server.code.store.index import CodeRepo
    from server.observability.budget_shape import current_budget_shape
    from tests.unit.test_code_grep_scan import _CH, NS, ORG

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", NS)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(lead, "definition_leads", _recorder(seen))

    def _body(name: str, qualified: str, start: int, line: int) -> dict[str, Any]:
        return {
            "symbol": name,
            "qualified_name": qualified,
            "symbol_id": qualified,
            "kind": "function",
            "tier": "treesitter",
            "path": "src/B.cpp",
            "start_line": start,
            "end_line": start + 4,
            "body": "parseInput(x); // cannot parse input",
            "lines": [line],
        }

    async def bodies(input, matches, budget, **kw):
        if not input.include_body:
            return {}
        return {
            "definitions": [
                _body("h", "B::h", 105, 105),
                _body("parseInput", "B::parseInput", 1, 2),
            ]
        }

    async def _empty(*a, **k):
        return {}

    async def go() -> tuple[Any, str]:
        with (
            patch.object(grep, "CodeRepo", return_value=CodeRepo(_CH())),
            patch.object(grep, "index_as_of", new=_empty),
            patch("server.code.app.common.index_as_of", new=_empty),
            patch.object(grep, "definitions_for", new=bodies),
        ):
            out = await grep.handle_code_grep(
                CodeGrepInput(org=ORG, namespace=NS, pattern="parseInput", **fields)
            )
            return out, current_budget_shape()

    out, shape = asyncio.run(go())
    return out, seen, shape


def test_code_grep_leads_with_the_definition_its_pattern_names(monkeypatch):
    out, seen, shape = _grep(monkeypatch, agent="ag", user_id="u")
    assert [(s["op"], s["rows"], s["who"]) for s in seen] == [
        ("code.grep", ["B::parseInput", "B::h"], ("ag", "u"))
    ]
    assert seen[0]["cap_s"] == math.inf
    dump = out.model_dump()
    assert list(dump)[0] == "lead" and dump["lead"][0]["symbol"] == "B::parseInput"
    assert shape == lead.LEAD_SHAPE


@pytest.mark.usefixtures("_intel_on")
def test_at_commit_pins_the_lead_of_code_symbol_and_code_grep_and_nothing_else(monkeypatch):
    pinned: list[tuple[str, str]] = []
    sentinel = _OLD

    async def pin(org, ns, sha, *, op, limit_s):
        pinned.append((op, sha))
        return sentinel if sha else None

    monkeypatch.setattr(lead, "pin", pin)
    _out, seen, _ = _symbol(monkeypatch, name="DB::Foo::bar", at_commit="abcd")
    assert seen[0]["pin"] is sentinel and pinned == [("code.symbol", "abcd")]
    _out, seen, _ = _grep(monkeypatch, at_commit="abcd")
    assert seen[0]["pin"] is sentinel and pinned[-1] == ("code.grep", "abcd")
    # no block, no commit resolved: lead=false and the edit read
    pinned.clear()
    _symbol(monkeypatch, name="DB::Foo::bar", lead=False, at_commit="abcd")
    _symbol(monkeypatch, edit=True, name="DB::Foo::bar")
    assert pinned == []


@pytest.mark.usefixtures("_intel_on")
def test_a_commit_that_does_not_resolve_refuses_the_call(monkeypatch):
    from server.core.errors import ValidationError

    async def pin(org, ns, sha, *, op, limit_s):
        if sha:
            raise ValidationError(f"{op}: at_commit {sha}: not in the indexed head")

    monkeypatch.setattr(lead, "pin", pin)
    with pytest.raises(ValidationError, match="code.symbol"):
        _symbol(monkeypatch, name="DB::Foo::bar", at_commit="abcd")
    with pytest.raises(ValidationError, match="code.grep"):
        _grep(monkeypatch, at_commit="abcd")
    # with no definition to lead with, the commit is not read and nothing is refused
    monkeypatch.setattr(lead, "lead_definition", lambda rows: None)
    _symbol(monkeypatch, name="DB::Foo::bar", at_commit="abcd")
    _grep(monkeypatch, at_commit="abcd")


def test_a_commit_the_wall_leaves_no_time_to_place_serves_no_block(monkeypatch):
    """Placing the commit runs under the block's wall, as the legs do: past it the call
    serves no block, never the head's, and notes why."""
    limits: list[tuple[str, float]] = []

    async def resolve(repo, org, ns, sha, *, op):
        await asyncio.sleep(30)

    async def placed(limit_s: float) -> None:
        with pytest.raises(TimeoutError):
            await lead.pin("o", "n", "abcd", op="code.grep", limit_s=limit_s)

    monkeypatch.setattr(lead.at_commit, "resolve", resolve)
    asyncio.run(placed(0.05))
    assert asyncio.run(lead.pin("o", "n", "", op="code.grep", limit_s=0.0)) is None
    real = lead.pin

    async def pin(org, ns, sha, *, op, limit_s):
        limits.append((op, limit_s))
        return await real(org, ns, sha, op=op, limit_s=min(limit_s, 0.05))

    noted: list[str] = []
    real_partial = degradations.partial

    def partial(provider, effect, reason=""):
        noted.append(effect)
        real_partial(provider, effect, reason)

    monkeypatch.setattr(lead, "pin", pin)
    monkeypatch.setattr(degradations, "partial", partial)
    out, seen, _ = _grep(monkeypatch, deadline_ms=5000, at_commit="abcd")
    assert seen == [] and "lead" not in out.model_dump()
    assert noted.count("lead_at_commit_deadline") == 1
    out, seen, _ = _symbol(monkeypatch, name="DB::Foo::bar", at_commit="abcd")
    assert seen == [] and "lead" not in out.model_dump()
    assert noted.count("lead_at_commit_deadline") == 2
    # each op's own wall: the lead budget, and grep's caller deadline less its reserve
    (grep_op, grep_limit), (symbol_op, symbol_limit) = limits
    assert (grep_op, symbol_op) == ("code.grep", "code.symbol")
    assert 0 < grep_limit <= 5.0 - lead.RESERVE_S
    assert 0 < symbol_limit < math.inf


def test_code_grep_caps_the_lead_at_the_callers_deadline_less_the_reserve(monkeypatch):
    out, seen, _ = _grep(monkeypatch, deadline_ms=5000, neighbours=True)
    reserve = settings.code_enrich_timeout_s
    assert seen[0]["reserve"] == reserve > lead.RESERVE_S
    assert 0 < seen[0]["cap_s"] <= 5.0 - reserve


_GREP_DEF = {
    "symbol": "parseInput",
    "qualified_name": "B::parseInput",
    "symbol_id": "B::parseInput",
    "kind": "function",
    "path": "src/B.cpp",
    "start_line": 1,
}


def _grep_then_lessons(
    monkeypatch,
    ops: _Ops,
    *,
    multiplier: float,
    lessons_s: float,
    before_legs_s: float = 0.0,
    after_legs_s: float = 0.0,
    auth: Any = None,
    notes: list[str] | None = None,
    **fields: Any,
) -> tuple[Any, str, float]:
    """A code.grep with `fields`, as `auth`, whose handler runs `before_legs_s` of other
    reads, `_grep_lead` over the legs of `ops` within its `deadline_ms`, then `after_legs_s`
    of other work, and whose lessons read answers one lesson after `lessons_s`: (the answer,
    the shape it is priced by, its seconds), and the request's `degraded` notes in `notes`.
    It runs on a manual clock that moves only while every task waits, so the seconds are
    exact."""
    import time

    from server.auth.context import set_current_auth
    from server.code.app import grep, result_lessons
    from server.code.domain import deadline as code_deadline
    from server.core import request_work
    from server.observability.budget_shape import current_budget_shape
    from tests.unit.clock_fake import idle_time

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "perf_counter", clock.monotonic)
    monkeypatch.setattr(settings, "latency_budget_multiplier", multiplier)
    monkeypatch.setattr(settings, "latency_budget_overrides", "")
    monkeypatch.setattr(settings, "code_enrich_timeout_s", 0.5)
    monkeypatch.setattr(settings, "code_result_lessons", True)
    monkeypatch.setattr(lead, "_ops", ops)

    async def namespaces(*a: Any, **k: Any) -> list[str]:
        await asyncio.sleep(lessons_s)
        return ["n"]

    async def lessons(*a: Any, **k: Any) -> Any:
        return result_lessons.path_lessons.Lessons([{"memory_key": "m1"}])

    monkeypatch.setattr(result_lessons.code_plane_reads, "lesson_namespaces", namespaces)
    monkeypatch.setattr(result_lessons.path_lessons, "lessons_for_paths", lessons)

    async def handler(input: CodeGrepInput) -> CodeGrepOutput:
        budget = code_deadline.start(input.deadline_ms, started=clock())
        await asyncio.sleep(before_legs_s)
        block = await grep._grep_lead(
            "o", "n", input, {"definitions": [_GREP_DEF]}, clock(), budget, 0, ""
        )
        await asyncio.sleep(after_legs_s)
        return CodeGrepOutput(matches=[], chunks_matched=0, lead=block)

    wrapped = result_lessons.WithLessons(handler, lambda input, out: ["src/a.py"])

    async def go() -> tuple[Any, str, float]:
        set_current_auth(auth)  # in the runner's context, so it ends with the run
        degradations.begin()
        bag = request_work.begin()
        bag.began = bag.last_mark = clock()  # its field defaults read the real clock
        query = CodeGrepInput(org="o", namespace="n", pattern="parseInput(", **fields)
        out = await wrapped(query)
        if notes is not None:
            notes.extend(degradations.current())
        return out, current_budget_shape(), clock() - bag.began

    with asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
        return runner.run(go())


def test_a_grep_wall_under_the_floor_keeps_the_base_price_and_the_lessons_bound(monkeypatch):
    """Priced by `lead` (200 ms here), the lessons read would have what is left of 200 ms and
    its 0.3 s answer would be cut; at the base price it keeps `code_enrich_timeout_s`."""
    monkeypatch.setattr(
        lead, "wall_s", lambda op, started, shape, reserve: lead.MIN_LEG_WALL_S - 0.01
    )
    ops = _Ops()
    out, shape, took = _grep_then_lessons(monkeypatch, ops, multiplier=0.2, lessons_s=0.3)
    assert ops.queries == {} and out.lead == [] and shape == ""
    assert out.lessons == [{"memory_key": "m1"}] and took == pytest.approx(0.3)


def test_a_grep_whose_legs_run_to_the_wall_still_serves_a_lessons_read_of_0_3_s(monkeypatch):
    """The legs leave code.grep's lessons read its whole bound, as on a call without them:
    a wall of 0.8 - 0.5 s, then 0.3 s of lessons. A 100 ms reserve would leave it 0.1 s."""
    out, shape, took = _grep_then_lessons(monkeypatch, _Ops(**_HANG), multiplier=0.8, lessons_s=0.3)
    assert shape == lead.LEAD_SHAPE
    assert {out.lead[0][leg]["unread"] for leg in lead.LEGS} == {"deadline"}
    assert out.lessons == [{"memory_key": "m1"}] and took == pytest.approx(0.3 + 0.3)


def test_a_grep_leg_cut_by_the_callers_deadline_reads_deadline_and_is_not_listed(monkeypatch):
    """`deadline_ms: 700` less the lessons read's 0.5 s bound caps the legs at 0.2 s, under
    the 0.5 s the `lead` budget leaves them: the cut is the call's own deadline working."""
    notes: list[str] = []
    out, shape, took = _grep_then_lessons(
        monkeypatch, _Ops(**_HANG), multiplier=1.0, lessons_s=0.0, deadline_ms=700, notes=notes
    )
    assert shape == lead.LEAD_SHAPE and took == pytest.approx(0.2)
    assert {out.lead[0][leg]["unread"] for leg in lead.LEGS} == {"deadline"}
    assert out.lessons == [{"memory_key": "m1"}] and notes == []


@pytest.mark.parametrize("caller", ["include_lessons: false", "a narrowed token"])
def test_a_grep_that_reads_no_lessons_gives_its_legs_the_whole_wall(monkeypatch, caller):
    """A grep whose lessons read will not run holds back `RESERVE_S`, not that read's
    bound: after 0.1 s of other reads, a 0.5 s callers leg answers inside the 0.8 s wall of
    the 1.0 s `lead` budget. A 0.5 s reserve would leave it 0.4 s."""
    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import request_read_narrowed

    async def callers(query: Any) -> Any:
        await asyncio.sleep(0.5)
        return CodeCallersOutput(edges=[], seed_symbols=[])

    fields: dict[str, Any] = {}
    if caller == "include_lessons: false":
        fields["include_lessons"] = False
    else:
        pinned = AuthInfo(
            subject="alice@x",
            org="o",
            namespaces=("n",),
            roles=("viewer",),
            is_service_account=False,
            read_scope="own_user",
            read_user_id="u1",
        )
        assert request_read_narrowed(pinned)
        fields["auth"] = pinned
    ops = _Ops(**{**_HANG, "code.callers": callers})
    out, shape, took = _grep_then_lessons(
        monkeypatch, ops, multiplier=1.0, lessons_s=0.0, before_legs_s=0.1, **fields
    )
    assert shape == lead.LEAD_SHAPE and "unread" not in out.lead[0]["callers"]
    assert {out.lead[0][leg]["unread"] for leg in ("tested", "changed_by")} == {"deadline"}
    assert out.lessons == [] and took == pytest.approx(0.1 + 0.8)


# How each leg refuses at once, and the block's `unread_of`; the control's callers leg
# runs to the wall instead.
_REFUSALS = {
    "busy": "callers:busy,tested:busy,changed_by:busy",
    "policy": "callers:policy,tested:policy,changed_by:policy",
    "unresolved": "callers:unresolved,tested:unresolved,changed_by:unresolved",
    "a mix": "callers:busy,tested:unresolved,changed_by:policy",
    "control": "callers:deadline,tested:busy,changed_by:busy",
}


def _refusing_legs(monkeypatch, how: str) -> _Ops:
    """Legs that hold no lane slot: refused (`busy`), denied by the policy gate or
    unresolved, as `how` names (`a mix`: one of each); in the `control` the callers leg
    hangs to the wall and the others are refused."""
    from server.identity.app import policy_gate
    from server.identity.domain.policy_rules import PolicyDecision

    busy, unresolved = ch.BusyError("no slot free"), NotFoundError("no such definition")
    denied = {"policy": set(_HANG), "a mix": {"code.symbol_history"}}.get(how, set())
    decision = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])

    async def gate(op, identity, raw_args, *, request_id=""):
        if op.name in denied:
            raise policy_gate.PolicyForbiddenError("denied", decision)

    monkeypatch.setattr(policy_gate, "gate", gate)
    behaviour: dict[str, Any] = {
        "busy": {op: busy for op in _HANG},
        "policy": {},
        "unresolved": {op: unresolved for op in _HANG},
        "a mix": {"code.callers": busy, "code.coverage_claim": unresolved},
        "control": {**{op: busy for op in _HANG}, "code.callers": "hang"},
    }[how]
    return _Ops(**behaviour)


def test_a_block_ran_only_when_a_leg_held_a_lane_slot_or_reached_the_wall(monkeypatch, real_client):
    """`Block.ran` over a real `CHClient`: false when every leg is refused at once, true
    when one leg's statement held a lane slot, and true when one ran until the wall."""
    from server.core.schema import status
    from tests.unit.clock_fake import idle_time

    ledger = [{"filename": f} for f in status.repo_migrations()]
    real_client(lambda sql: ledger if "loom._migrations" in sql else [])

    async def reads(query: Any) -> Any:
        await ch.get_client().query_all("SELECT 1")
        return CodeCallersOutput(edges=[], seed_symbols=[])

    def block(**behaviour: Any) -> Any:
        monkeypatch.setattr(
            lead, "_ops", _Ops(**{**{op: ch.BusyError("x") for op in _HANG}, **behaviour})
        )
        monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 0.3)
        call = lead.definition_leads("code.symbol", "o", "n", _ROWS, started=0, **_WHO)
        with asyncio.Runner() as runner, idle_time(runner.get_loop(), ManualClock(t=100.0)):
            return runner.run(call)

    refused = block()
    assert not refused.ran and lead.unread_of(refused.entries) == _REFUSALS["busy"]
    held = block(**{"code.callers": reads})
    assert held.ran and lead.unread_of(held.entries) == "tested:busy,changed_by:busy"
    assert block(**{"code.callers": "hang"}).ran


@pytest.mark.parametrize("how", list(_REFUSALS))
def test_a_grep_whose_legs_all_refused_at_once_keeps_the_base_price(monkeypatch, how):
    """The block is served with each leg's reason, and the call keeps the price it has
    without it; in the control a leg runs to the 0.5 s wall (1.0 s less the lessons read's
    0.5 s) and the call is priced by `lead`."""
    ops = _refusing_legs(monkeypatch, how)
    out, shape, took = _grep_then_lessons(monkeypatch, ops, multiplier=1.0, lessons_s=0.0)
    ran = how == "control"
    assert lead.unread_of(out.lead) == _REFUSALS[how]
    assert shape == (lead.LEAD_SHAPE if ran else "")
    assert took == pytest.approx(0.5 if ran else 0.0)


@pytest.mark.usefixtures("_intel_on")
@pytest.mark.parametrize("how", list(_REFUSALS))
def test_a_symbol_lookup_whose_legs_all_refused_at_once_keeps_the_base_price(monkeypatch, how):
    """As for code.grep: with every leg refused, denied or unresolved at once the lookup is
    priced as with `lead: false`; in the control it is priced by `lead`."""
    ops = _refusing_legs(monkeypatch, how)
    monkeypatch.setattr(lead, "_ops", ops)
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 0.3)
    out, _seen, shape = _symbol(
        monkeypatch, real_leads=True, clock=ManualClock(t=100.0), name="DB::Foo::bar"
    )
    _no, _seen, unled = _symbol(monkeypatch, name="DB::Foo::bar", lead=False)
    assert lead.unread_of(out.lead) == _REFUSALS[how]
    assert shape == (lead.LEAD_SHAPE if how == "control" else unled) and unled == ""


@pytest.mark.usefixtures("_intel_on")
def test_a_block_whose_legs_all_answered_stamps_no_lead_unread_on_the_span(monkeypatch):
    """`lead_unread` is left off the span when every leg answered, as it is off the trace
    row, for code.symbol and code.grep."""
    from server.code.app import grep
    from server.code.app.symbol import symbol as h

    stamped: list[Any] = []

    def record(**facts: Any) -> None:
        if "lead_unread" in facts:
            stamped.append(facts["lead_unread"])

    monkeypatch.setattr(h, "set_code_span_attributes", record)
    monkeypatch.setattr(grep, "set_code_span_attributes", record)
    _symbol(monkeypatch, name="DB::Foo::bar")
    _grep(monkeypatch)
    assert stamped == [None, None]


def test_a_default_grep_whose_legs_run_to_the_wall_finishes_inside_its_priced_budget(
    monkeypatch,
):
    """Work after the legs takes part of the lessons read's reserve: the read stops where
    the `lead` price (800 ms here) ends, though alone it may take `code_enrich_timeout_s`
    (it would end the call at 0.3 + 0.3 + 0.5 s)."""
    out, _shape, took = _grep_then_lessons(
        monkeypatch, _Ops(**_HANG), multiplier=0.8, lessons_s=10.0, after_legs_s=0.3
    )
    assert out.lessons == [] and took == pytest.approx(0.8)


def test_code_grep_leads_only_a_first_page_of_bodies(monkeypatch):
    for kw in ({"lead": False}, {"include_body": False}):
        out, seen, shape = _grep(monkeypatch, **kw)
        assert seen == [] and "lead" not in out.model_dump() and shape == "", kw


def test_the_grep_trace_row_names_lead_only_when_it_is_false():
    from server.code.app.grep import _grep_trace_args

    query = CodeGrepInput(org="o", namespace="n", pattern="bar")
    assert "lead" not in _grep_trace_args(query)
    assert _grep_trace_args(query.model_copy(update={"lead": False}))["lead"] is False


def test_code_grep_leads_no_continuation_or_related_answer(monkeypatch):
    from server.code.app import grep

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(lead, "definition_leads", _recorder(seen))
    bodies = {"definitions": [dict(_DEF, symbol="bar")]}
    query = CodeGrepInput(org="o", namespace="n", pattern="bar")
    for offset, related in ((10, ""), (0, "bar")):
        args = ("o", "n", query, bodies, 0.0, None, offset, related)
        assert asyncio.run(grep._grep_lead(*args)) == []
    assert seen == []


def test_the_sdk_sends_lead_false_only_when_asked():
    from sdk.python.loom.code import CodeClient

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Transport:
        async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
            sent.append((path, body))
            return {}

    class _Agent:
        org = "o"
        transport = _Transport()

    api = CodeClient.__new__(CodeClient)
    api._agent = _Agent()

    async def go() -> None:
        await api.symbol("A::f")
        await api.grep("f(")
        await api.symbol("A::f", lead=False)
        await api.grep("f(", lead=False)

    asyncio.run(go())
    assert [(path, body.get("lead")) for path, body in sent] == [
        ("/v1/code.symbol", None),
        ("/v1/code.grep", None),
        ("/v1/code.symbol", False),
        ("/v1/code.grep", False),
    ]


# ------------------------------------------------------------------ callers inside Loom

_INPUTS = {"CodeSymbolInput": "code.symbol", "CodeGrepInput": "code.grep"}


def _call_name(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _keys(d: ast.Dict) -> set[Any]:
    return {k.value for k in d.keys if isinstance(k, ast.Constant)}


def _inputs_of(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """`fn`'s parameters annotated as an input of either op."""
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    return {
        a.arg
        for a in args
        if a.annotation is not None
        and any(_call_name(n) in _INPUTS for n in ast.walk(a.annotation))  # type: ignore[arg-type]
    }


def _built_inputs(tree: ast.AST) -> list[tuple[int, set[Any]]]:
    """(line, the fields it names) of every input built for either op: a constructor call,
    `CodeSymbolInput.model_validate({...})`, a by-name call `("code.symbol", {...})`, and a
    copy of an input parameter sent to another namespace (`model_copy(update={"namespace":
    ...})`, a request of its own; a copy that keeps the namespace continues its caller's).
    The fields of a dict held in a variable (`model_validate(args)`, `("code.symbol",
    args)`, `model_copy(update=changes)`) cannot be read without running the code, so
    those forms are not seen; a constructor with `**fields` names no `lead` and is
    reported."""
    out: list[tuple[int, set[Any]]] = []

    def visit(node: ast.AST, inputs: frozenset[str]) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inputs = inputs | _inputs_of(node)
        if isinstance(node, ast.Call):
            func, update = (
                node.func,
                next((k.value for k in node.keywords if k.arg == "update"), None),
            )
            if _call_name(func) in _INPUTS:
                out.append((node.lineno, {k.arg for k in node.keywords}))
            elif isinstance(func, ast.Attribute) and _call_name(func.value) in _INPUTS:
                if (
                    func.attr == "model_validate"
                    and node.args
                    and isinstance(node.args[0], ast.Dict)
                ):
                    out.append((node.lineno, _keys(node.args[0])))
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == "model_copy"
                and isinstance(func.value, ast.Name)
                and func.value.id in inputs
                and isinstance(update, ast.Dict)
                and "namespace" in _keys(update)
            ):
                out.append((node.lineno, _keys(update)))
        elif (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 2
            and isinstance(node.elts[0], ast.Constant)
            and node.elts[0].value in _INPUTS.values()
            and isinstance(node.elts[1], ast.Dict)
        ):
            out.append((node.lineno, _keys(node.elts[1])))
        for child in ast.iter_child_nodes(node):
            visit(child, inputs)

    visit(tree, frozenset())
    return out


def test_the_caller_check_reads_each_literal_form_of_an_input():
    source = (
        "CodeSymbolInput(name='f', lead=False)\n"
        "CodeGrepInput.model_validate({'pattern': 'f(', 'lead': False})\n"
        "CodeSymbolInput.model_validate({'name': 'f'})\n"
        "plan = [('code.grep', {'pattern': 'f('})]\n"
        "CodeSymbolInput(**fields)\n"
        "CodeSymbolInput.model_validate(args)\n"
    )
    assert _built_inputs(ast.parse(source)) == [
        (1, {"name", "lead"}),
        (2, {"pattern", "lead"}),
        (3, {"name"}),
        (4, {"pattern"}),
        (5, {None}),
    ]


def test_every_caller_inside_loom_says_whether_it_wants_the_block():
    """A unit test stubs the legs out (tests/unit/conftest.py), so a caller inside Loom
    that forgot `lead` would pass and run three legs a call in production: every input it
    builds for code.symbol or code.grep (`_built_inputs`) names `lead`."""
    built, missing = 0, []
    for path in sorted(Path("server").rglob("*.py")):
        if path.parts[1] == "transport":
            continue
        for line, fields in _built_inputs(ast.parse(path.read_text(), str(path))):
            built += 1
            if "lead" not in fields:
                missing.append(f"{path}:{line}")
    assert missing == []
    # the presence fan-outs' copies and the callers' own inputs are all seen
    assert built >= 6


def test_a_location_rows_ids_are_walked_from_its_location():
    """A row the location read gave several ids, a twin of both tiers or an overload with
    its file's compiler ids, is asked for by its location, which seeds them all; its symbol
    id seeds one. Any other row is asked by its id: a row a read without revisions joined
    (no `extent_commit`) can hold another definition's ids, a nested row's location also
    seeds what encloses it, and a path with a space does not read back as a location."""
    twin = {
        "qualified_name": "A::f",
        "path": "src/a.cpp",
        "start_line": 30,
        "end_line": 40,
        "symbol_id": "c1",
        "tier_ids": ["c1", "p1"],
        "extent_commit": "new",
    }
    overload = {**twin, "symbol_id": "p2", "tier_ids": None, "overload_ids": ["c1", "c2"]}
    joined = {k: v for k, v in twin.items() if k != "extent_commit"}
    single = {**twin, "tier_ids": None}
    outer = {**twin, "qualified_name": "A::g", "start_line": 1, "end_line": 50}
    spaced = {**twin, "path": "src/my file.cpp"}
    callers = lead.LEGS["callers"][1]
    for row in (twin, overload):
        picked = lead.lead_definition([row])
        assert picked is not None and picked["location"] == "src/a.cpp:30"
        assert callers(picked, None)["name"] == "src/a.cpp:30"
    for rows in ([joined], [single], [twin, outer], [spaced]):
        picked = lead.lead_definition(rows)
        assert picked is not None and "location" not in picked
        assert callers(picked, None)["symbol_id"] == rows[0]["symbol_id"]


def test_a_location_that_now_holds_another_definition_answers_no_callers(monkeypatch) -> None:
    """The callers leg asks a row by its location; a file re-read in between can put
    another definition there, whose callers are not the picked row's."""
    rows = [
        {
            "qualified_name": "A::f",
            "path": "src/a.cpp",
            "start_line": 3,
            "end_line": 9,
            "symbol_id": "c1",
            "tier_ids": ["c1", "p1"],
            "extent_commit": "head",
        }
    ]
    moved = _Ops(**{"code.callers": lambda q: CodeCallersOutput(edges=[], seed_symbols=["B::g"])})
    entries, _ = _run_leads(monkeypatch, moved, rows=rows)
    assert moved.queries["code.callers"].name == "src/a.cpp:3"
    assert entries[0]["callers"] == {"unread": "unresolved"}
    answer = CodeCallersOutput(edges=[], seed_symbols=["A::f"])
    entries, _ = _run_leads(monkeypatch, _Ops(**{"code.callers": lambda q: answer}), rows=rows)
    assert entries[0]["callers"] == lead.callers_entry(answer)


_LABELS = ("agent", "user_id", "session_id")
_SHOWN = {"op": "breadth_within", "within": "1h", "cmp": "gte", "value": 0}
# One rule's condition whose six leaves all hold, so the gate reads each of them and the
# rule denies: a leaf over the event trace and a `breadth_within` leaf, each keyed by
# agent, by user and by session.
_EVERY_KEY = {
    "op": "all",
    "of": [
        {**leaf, "key": key} for leaf in (_ALWAYS, _SHOWN) for key in ("agent", "user", "session")
    ],
}


def _bound(pin: dict[str, Any]) -> dict[str, Any]:
    """The labels a leaf's statement is bound to."""
    return {k: pin[k] for k in ("p_agent", "p_user", "p_session", "p_recorded") if k in pin}


@pytest.mark.parametrize(
    ("transport", "sent", "filed"),
    [
        pytest.param(
            "http", {"agent": "bot", "user_id": "u7", "session_id": "s9"}, ("bot", "u7", "s9")
        ),
        pytest.param("http", {"agent": "", "user_id": ""}, ("", "", "-")),
        pytest.param("mcp", {"session_id": "s9"}, ("-", "-", "s9")),
        pytest.param("mcp with an agent default", {"session_id": "s9"}, ("client", "-", "s9")),
    ],
    ids=[
        "the three sent",
        "agent and user sent empty",
        "a session sent over mcp",
        "no agent sent over mcp on a connection with an agent default",
    ],
)
def test_a_lead_answer_is_judged_as_a_call_of_its_op_sent_with_the_same_labels(
    monkeypatch: pytest.MonkeyPatch,
    rules: _Rules,
    transport: str,
    sent: dict[str, str],
    filed: tuple[str, str, str],
) -> None:
    """Fails when the gate judges a lead answer of `code.grep` under another agent, user
    or session than the `code.grep` call's ledger row is filed under: the leaves of a rule
    on the three leg ops, keyed by agent, by user and by session, are bound for each
    answer to what they are bound to for `code.callers` sent directly with the same
    labels, and each answer's decision row carries the three of the ledger row. A session
    the call sent, an agent or user it sent empty, and the agent of an MCP connection
    that has defaults, for a call that names none, are the cases an ask with the leg
    query's own labels gets wrong. Fails also when a denied answer reads another reason
    than `policy`."""
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")
    monkeypatch.setattr(lead, "_ops", _Ops())
    monkeypatch.setattr(lead, "wall_s", lambda op, started, shape, reserve: 5.0)
    monkeypatch.setattr("server.insights.app.mentor.call_hint", lambda *_a, **_k: None)
    rules.stored[("o", "n")] = [{**_rule(_EVERY_KEY), "actions": list(_HANG)}]
    blocks: list[list[dict[str, Any]]] = []

    async def grep(input: CodeGrepInput) -> CodeGrepOutput:
        block = await lead.definition_leads(  # as `grep._lead` starts the block
            "code.grep",
            input.org,
            input.namespace,
            _ROWS,
            agent=input.agent,
            user_id=input.user_id,
            started=0,
        )
        blocks.append(block.entries)
        return CodeGrepOutput(matches=[], chunks_matched=0)

    async def callers(input: Any) -> CodeCallersOutput:
        raise AssertionError("the rule denies the call before its handler")

    ops = {
        name: dataclasses.replace(OPERATIONS_BY_NAME[name], handler=handler)
        for name, handler in (("code.grep", grep), ("code.callers", callers))
    }
    rows: list[Any] = []
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    if transport == "mcp with an agent default":
        monkeypatch.setattr(mcp_call, "_caller_defaults", _client_defaults)

    def send(name: str, body: dict[str, Any]) -> bool:
        """Whether the call was served."""
        if transport == "http":
            return bool(wired.post(ops[name], body).status_code == 200)
        return not wired.call(ops[name], body)["isError"]

    assert not send("code.callers", {"name": "A::f", **sent})
    (direct,) = rows
    assert (direct.agent, direct.user_id, direct.session_id) == filed
    (decision,) = rules.decisions
    assert tuple(decision[k] for k in _LABELS) == filed
    asked = rules.pins()
    exposed = (sent.get("agent") or "-", sent.get("user_id") or "-", "-")
    assert [_bound(pin) for pin in asked] == [
        {"p_agent": filed[0]},
        {"p_agent": filed[0], "p_user": filed[1]},
        {"p_agent": filed[0], "p_session": filed[2]},
        {"p_agent": exposed[0], "p_recorded": sorted({exposed[0], filed[0]})},
        {"p_user": exposed[1], "p_recorded": sorted({exposed[1], filed[1]})},
        {"p_session": exposed[2], "p_recorded": sorted({exposed[2], filed[2]})},
    ]
    rows.clear()
    rules.leaves.clear()
    rules.decisions.clear()

    assert send("code.grep", {"pattern": "A::f", **sent})
    (row,) = rows
    assert (row.operation, row.agent, row.user_id, row.session_id) == ("code.grep", *filed)
    ((entry,),) = blocks
    assert [entry[name] for name in lead.LEGS] == [{"unread": "policy"}] * 3
    assert sorted(d["operation"] for d in rules.decisions) == sorted(_HANG)
    assert [tuple(d[k] for k in _LABELS) for d in rules.decisions] == [filed] * 3

    def ordered(pins: list[dict[str, Any]]) -> list[str]:
        return sorted(json.dumps(pin, sort_keys=True) for pin in pins)

    assert ordered(rules.pins()) == ordered(asked * 3)
