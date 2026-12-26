"""A read that ranks or links by merged-PR history stays inside the namespace's indexed
head. The ledger is filled from the forge up to now, so an index of an older checkout
holds changes its code does not have: each bounded reader leaves them out, a namespace
at its branch tip reads what it read before, and the ingest pass publishes where the
head sits in the ledger's clock. The readers run real SQL on clickhouse-local; the
publisher runs real git on a repository the test builds."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import history_bound
from server.code.store.index import CodeRepo
from server.code.store.index.sql import HISTORY_UNTIL_KEY
from server.core.ch import sequential_reads_active
from tests.unit import clickhouse_local

local = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS = "o", "n"
# The trailing-window readers compare with the server's now(), so the ledger's times are
# days before the test's own start.
_START = datetime.now(UTC).replace(microsecond=0)
_SHA = {n: str(n) * 40 for n in (1, 2, 3, 4)}
_MERGED_DAYS_AGO = {1: 60, 2: 30, 3: 10, 4: 5}
_OLD = ["src/x.py", "tests/test_x.py"]
_LATER = ["src/x.py", "src/later.py", "tests/test_fix.py"]


def _merged_at(pr: int) -> datetime:
    return _START - timedelta(days=_MERGED_DAYS_AGO[pr])


def _pr(number: int, files: list[str]) -> str:
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, author, labels, "
        "files, merge_commit_sha, merged_at, lexemes, linked_issues) VALUES "
        f"('{ORG}', '{NS}', {number}, 'Fix quota', 'dev', ['pr-bugfix'], {files!r}, "
        f"'{_SHA[number]}', '{_merged_at(number):%Y-%m-%d %H:%M:%S}', 'quota fix', [7])"
    )


def _state(key: str, value: str, detail: str = "") -> str:
    return (
        "INSERT INTO loom.code_index_state (org, namespace, state_key, state_value, detail) "
        f"VALUES ('{ORG}', '{NS}', '{key}', '{value}', '{detail}')"
    )


def _head_at(pr: int, *, resolved_for: int | None = None) -> list[str]:
    """The index is at change `pr`'s merge commit; the published bound is that change's
    merge time, resolved for the head (or for `resolved_for`'s commit, an earlier head)."""
    return [
        _state("git_head", _SHA[pr]),
        _state(
            HISTORY_UNTIL_KEY,
            str(int(_merged_at(pr).timestamp())),
            detail=_SHA[pr if resolved_for is None else resolved_for],
        ),
    ]


def _repo(*state: str) -> CodeRepo:
    """Changes 1 and 2 touch a source file and its test; changes 3 and 4, merged later,
    touch the same source file, a file they add and the test of their fix."""
    return CodeRepo(
        clickhouse_local.LocalCH(  # type: ignore[arg-type]  # Only reads use this fixture.
            clickhouse_local.ddl("code_pr_history"),
            clickhouse_local.ddl("code_index_state"),
            _pr(1, _OLD),
            _pr(2, _OLD),
            _pr(3, _LATER),
            _pr(4, _LATER),
            *state,
        )
    )


def _numbers(rows: list[dict[str, Any]]) -> list[int]:
    return sorted(int(r["pr_number"]) for r in rows)


_Read = Callable[[CodeRepo], Awaitable[Any]]


async def _recent(r: CodeRepo) -> Any:
    return _numbers(await r.recent_prs(ORG, NS, days=365, limit=10))


async def _among(r: CodeRepo) -> Any:
    return _numbers(await r.prs_among(ORG, NS, [1, 2, 3, 4]))


async def _for_path(r: CodeRepo) -> Any:
    return _numbers(await r.pr_history_for(ORG, NS, paths=["src/x.py"], limit=10))


async def _under(r: CodeRepo) -> Any:
    return _numbers(await r.pr_history_under(ORG, NS, prefix="src/"))


async def _co_change_counts(r: CodeRepo) -> Any:
    return await r.co_change_counts(
        ORG, NS, def_paths=["tests/test_x.py", "tests/test_fix.py"], near_paths=["src/x.py"]
    )


async def _churn_touching(r: CodeRepo) -> Any:
    since = _START - timedelta(days=365)
    return _numbers(await r.pr_churn_touching(ORG, NS, paths=["src/x.py"], since=since))


async def _search(r: CodeRepo) -> Any:
    return _numbers(await r.pr_history_search(ORG, NS, ["quota"], [1.0]))


async def _corpus(r: CodeRepo) -> Any:
    return await r.pr_corpus_stats(ORG, NS, ["quota"])


async def _churn_for(r: CodeRepo) -> Any:
    return await r.pr_churn_for(ORG, NS, ["src/x.py", "src/later.py"])


async def _churn_ranked(r: CodeRepo) -> Any:
    return await r.pr_churn_ranked(ORG, NS)


async def _first_owner(r: CodeRepo) -> Any:
    owners = await r.first_owner_of_paths(ORG, NS, ["src/x.py", "src/later.py"])
    return {path: pr for path, (pr, _) in owners.items()}


async def _census(r: CodeRepo) -> Any:
    return await r.pr_category_census(ORG, NS, "src")


async def _file_pairs(r: CodeRepo) -> Any:
    return sorted(
        (p["src_path"], p["test_path"], int(p["n"])) for p in await r.pr_file_pairs(ORG, NS)
    )


async def _overlapping(r: CodeRepo) -> Any:
    return _numbers(
        await r.prs_overlapping_paths(ORG, NS, ["src/x.py", "src/later.py"], exclude_pr=0)
    )


async def _merged_after(r: CodeRepo) -> Any:
    rows = await r.prs_merged_after(
        ORG,
        NS,
        paths=[],
        dirs=["src/"],
        since_at=_START - timedelta(days=365),
        since_pr=0,
        until_at=None,
        branch="",
        limit=10,
    )
    return _numbers(rows)


async def _co_change_rows(r: CodeRepo) -> Any:
    rows = await r.co_change_rows(ORG, NS, prs=10, min_together=2, min_conf=0.0, limit=100)
    return sorted((row["a"], row["b"], int(row["together"])) for row in rows)


# Each bounded reader with what it returns inside the head at change 2, and from the
# whole ledger.
_READS: list[tuple[str, _Read, Any, Any]] = [
    ("recent_prs", _recent, [1, 2], [1, 2, 3, 4]),
    ("prs_among", _among, [1, 2], [1, 2, 3, 4]),
    ("pr_history_for", _for_path, [1, 2], [1, 2, 3, 4]),
    ("pr_history_under", _under, [1, 2], [1, 2, 3, 4]),
    (
        "co_change_counts",
        _co_change_counts,
        {"tests/test_x.py": 2},
        {"tests/test_x.py": 2, "tests/test_fix.py": 2},
    ),
    ("pr_churn_touching", _churn_touching, [1, 2], [1, 2, 3, 4]),
    ("pr_history_search", _search, [1, 2], [1, 2, 3, 4]),
    ("pr_corpus_stats", _corpus, ([2], 2), ([4], 4)),
    ("pr_churn_for", _churn_for, {"src/x.py": 2}, {"src/x.py": 4, "src/later.py": 2}),
    (
        "pr_churn_ranked",
        _churn_ranked,
        [("src/x.py", 2), ("tests/test_x.py", 2)],
        [("src/x.py", 4), ("src/later.py", 2), ("tests/test_fix.py", 2), ("tests/test_x.py", 2)],
    ),
    ("first_owner_of_paths", _first_owner, {"src/x.py": 1}, {"src/x.py": 1, "src/later.py": 3}),
    ("pr_category_census", _census, {"pr-bugfix": 2}, {"pr-bugfix": 4}),
    (
        "pr_file_pairs",
        _file_pairs,
        [("src/x.py", "tests/test_x.py", 2)],
        [
            ("src/later.py", "tests/test_fix.py", 2),
            ("src/x.py", "tests/test_fix.py", 2),
            ("src/x.py", "tests/test_x.py", 2),
        ],
    ),
    ("prs_overlapping_paths", _overlapping, [1, 2], [1, 2, 3, 4]),
    ("prs_merged_after", _merged_after, [1, 2], [1, 2, 3, 4]),
    (
        "co_change_rows",
        _co_change_rows,
        [("src/x.py", "tests/test_x.py", 2), ("tests/test_x.py", "src/x.py", 2)],
        [
            ("src/later.py", "src/x.py", 2),
            ("src/later.py", "tests/test_fix.py", 2),
            ("src/x.py", "src/later.py", 2),
            ("src/x.py", "tests/test_fix.py", 2),
            ("src/x.py", "tests/test_x.py", 2),
            ("tests/test_fix.py", "src/later.py", 2),
            ("tests/test_fix.py", "src/x.py", 2),
            ("tests/test_x.py", "src/x.py", 2),
        ],
    ),
]
_IDS = [name for name, *_ in _READS]


@local
@pytest.mark.parametrize(("read", "inside"), [(r, i) for _, r, i, _ in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_an_index_of_an_older_checkout_links_nothing_from_later_changes(
    read: _Read, inside: Any
) -> None:
    """The index is at change 2 and the ledger runs through change 4. The head's own
    change, merged at the bound, contributes; changes 3 and 4 do not."""
    assert await read(_repo(*_head_at(2))) == inside


@local
@pytest.mark.parametrize(("read", "whole"), [(r, w) for _, r, _, w in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_a_namespace_at_its_branch_tip_reads_the_whole_ledger(
    read: _Read, whole: Any
) -> None:
    assert await read(_repo(*_head_at(4))) == whole


@local
@pytest.mark.asyncio
async def test_no_bound_applies_without_a_row_for_the_current_head() -> None:
    """A namespace no pass has published for, and one whose head moved since the row
    was resolved, read the whole ledger: the row of another head says nothing."""
    assert await _file_pairs(_repo()) == _READS[_IDS.index("pr_file_pairs")][3]
    assert await _for_path(_repo(_state("git_head", _SHA[2]))) == [1, 2, 3, 4]
    assert await _for_path(_repo(*_head_at(2, resolved_for=1))) == [1, 2, 3, 4]


@local
@pytest.mark.asyncio
async def test_a_read_of_the_whole_ledger_lifts_the_bound() -> None:
    repo = _repo(*_head_at(2))
    for_path = await repo.pr_history_for(ORG, NS, paths=["src/x.py"], limit=10, within_head=False)
    assert _numbers(for_path) == [1, 2, 3, 4]
    among = await repo.prs_among(ORG, NS, [1, 2, 3, 4], within_head=False)
    assert _numbers(among) == [1, 2, 3, 4]
    search = await repo.pr_history_search(ORG, NS, ["quota"], [1.0], within_head=False)
    assert _numbers(search) == [1, 2, 3, 4]
    assert await repo.pr_corpus_stats(ORG, NS, ["quota"], within_head=False) == ([4], 4)


@local
@pytest.mark.asyncio
async def test_a_history_read_before_a_time_keeps_the_prs_merged_before_it() -> None:
    repo = _repo()
    naive = _merged_at(3).replace(tzinfo=None)
    rows = await repo.pr_history_for(
        ORG, NS, paths=["src/x.py"], limit=10, within_head=False, before=naive
    )
    assert _numbers(rows) == [1, 2]


@local
@pytest.mark.asyncio
async def test_the_newest_merge_among_commits_is_read_in_the_ledgers_clock() -> None:
    repo = _repo()
    merged = int(_merged_at(2).timestamp())
    assert await repo.newest_merge_among(ORG, NS, ["f" * 40, _SHA[2], _SHA[1]]) == merged
    assert await repo.newest_merge_among(ORG, NS, ["f" * 40]) == 0
    assert await repo.newest_merge_among(ORG, NS, []) == 0


# ---------------------------------------------------------------- the published row

_COMMITTED = 1_700_000_000  # the committer time of the first commit, unix seconds


def _git(cwd: Path, *args: str, committed: int = _COMMITTED) -> str:
    stamp = f"{committed} +0000"
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    )
    return done.stdout.strip()


@pytest.fixture
def chain(tmp_path: Path) -> tuple[str, list[str]]:
    """A repository of three first-parent commits, one hour apart: (git dir, their
    shas oldest first)."""
    _git(tmp_path, "init", "-q", "-b", "main")
    shas = []
    for i in range(3):
        (tmp_path / "a.txt").write_text(f"{i}\n")
        _git(tmp_path, "add", ".", committed=_COMMITTED + 3600 * i)
        _git(tmp_path, "commit", "-q", "-m", f"change {i}", committed=_COMMITTED + 3600 * i)
        shas.append(_git(tmp_path, "rev-parse", "HEAD"))
    return str(tmp_path / ".git"), shas


class _Ledger:
    """The state rows and the merge times of the commits the ledger holds."""

    def __init__(self, head: str, merged: dict[str, int]) -> None:
        self.state: dict[str, dict[str, str]] = {"git_head": {"value": head, "detail": ""}}
        self.merged = merged
        self.writes = 0

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, str]]:
        return self.state

    async def newest_merge_among(self, org: str, ns: str, shas: list[str]) -> int:
        return max((self.merged[s] for s in shas if s in self.merged), default=0)

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.writes += 1
        self.state[key] = {"value": value, "detail": detail}


def _cfg(git_dir: str) -> Any:
    return SimpleNamespace(org=ORG, namespace=NS, git_dir=git_dir)


@pytest.mark.asyncio
async def test_the_bound_is_the_merge_time_of_the_newest_change_the_head_contains(
    chain: tuple[str, list[str]],
) -> None:
    """The forge recorded the head's merge forty minutes after its commit, as a merge
    queue does: the bound is the recorded merge, so the head's own change is inside.
    A second pass that resolves the same bound writes nothing."""
    git_dir, (first, _, head) = chain
    landed = _COMMITTED + 2 * 3600 + 2400
    repo = _Ledger(head, {first: _COMMITTED + 1, head: landed})
    await history_bound.publish(_cfg(git_dir), repo)
    assert repo.state[HISTORY_UNTIL_KEY] == {"value": str(landed), "detail": head}
    await history_bound.publish(_cfg(git_dir), repo)
    assert repo.writes == 1


@pytest.mark.asyncio
async def test_a_head_the_ledger_does_not_name_is_bound_by_its_newest_ancestor_there(
    chain: tuple[str, list[str]],
) -> None:
    """The head is a commit pushed past the last merged change: that change's merge
    time bounds it. When the ledger names none of the head's commits, the head's
    committer time does, and a change the ledger gains later moves the bound."""
    git_dir, (_, second, head) = chain
    repo = _Ledger(head, {second: _COMMITTED + 3600 + 7})
    await history_bound.publish(_cfg(git_dir), repo)
    assert repo.state[HISTORY_UNTIL_KEY] == {"value": str(_COMMITTED + 3600 + 7), "detail": head}

    unknown = _Ledger(head, {})
    await history_bound.publish(_cfg(git_dir), unknown)
    assert unknown.state[HISTORY_UNTIL_KEY]["value"] == str(_COMMITTED + 2 * 3600)
    unknown.merged[head] = _COMMITTED + 2 * 3600 + 1
    await history_bound.publish(_cfg(git_dir), unknown)
    assert unknown.state[HISTORY_UNTIL_KEY]["value"] == str(_COMMITTED + 2 * 3600 + 1)


@pytest.mark.asyncio
async def test_an_earlier_checkout_is_bound_before_the_changes_merged_after_it(
    chain: tuple[str, list[str]],
) -> None:
    git_dir, (first, second, third) = chain
    merged = {first: _COMMITTED + 1, second: _COMMITTED + 3601, third: _COMMITTED + 7201}
    repo = _Ledger(first, merged)
    await history_bound.publish(_cfg(git_dir), repo)
    assert repo.state[HISTORY_UNTIL_KEY] == {"value": str(_COMMITTED + 1), "detail": first}


@pytest.mark.asyncio
async def test_bound_of_takes_the_newest_ledger_merge_else_the_heads_time() -> None:
    """The head's first-parent commits are given, head first, so no mirror is read. The
    newest merge the ledger records among them bounds the head; a chain the ledger
    names no commit of is bound by the head's committer time."""
    head, parent, root = "c" * 40, "b" * 40, "a" * 40
    chain = [(head, _COMMITTED + 7200), (parent, _COMMITTED + 3600), (root, _COMMITTED)]
    merged = {parent: _COMMITTED + 3640, root: _COMMITTED + 9}
    cfg = _cfg("")
    assert await history_bound.bound_of(cfg, _Ledger(head, merged), chain) == _COMMITTED + 3640
    assert await history_bound.bound_of(cfg, _Ledger(head, {}), chain) == _COMMITTED + 7200


@local
@pytest.mark.asyncio
async def test_the_row_a_pass_writes_bounds_the_reads_of_the_same_store(
    chain: tuple[str, list[str]], tmp_path: Path
) -> None:
    """Real git and a kept store: three changes merged a second after their commits,
    the index at the second. The pass writes the row; the read stops at the head."""
    git_dir, shas = chain
    store = tmp_path / "store"
    store.mkdir()
    ch = clickhouse_local.KeptCH(
        store, clickhouse_local.ddl("code_pr_history"), clickhouse_local.ddl("code_index_state")
    )
    repo = CodeRepo(ch)
    await ch.insert(
        "loom.code_pr_history",
        [
            {
                "org": ORG,
                "namespace": NS,
                "pr_number": i + 1,
                "files": ["a.txt"],
                "merge_commit_sha": sha,
                # JSONEachRow can infer offset-bearing timestamps as strings and store zero.
                "merged_at": _COMMITTED + 3600 * i + 1,
            }
            for i, sha in enumerate(shas)
        ],
    )
    await repo.set_state(ORG, NS, "git_head", shas[1])
    assert _numbers(await repo.pr_history_for(ORG, NS, paths=["a.txt"], limit=10)) == [1, 2, 3]

    await history_bound.publish(_cfg(git_dir), repo)

    row = (await repo.all_state(ORG, NS))[HISTORY_UNTIL_KEY]
    assert (row["value"], row["detail"]) == (str(_COMMITTED + 3600 + 1), shas[1])
    assert _numbers(await repo.pr_history_for(ORG, NS, paths=["a.txt"], limit=10)) == [1, 2]


@pytest.mark.asyncio
async def test_publishing_never_fails_the_pass(chain: tuple[str, list[str]]) -> None:
    """No indexed head: nothing to resolve. A head the mirror lacks, or a store that is
    down: the row stays as it was, and the reads ignore a row of another head."""
    git_dir, (_, _, head) = chain
    empty = _Ledger("", {})
    await history_bound.publish(_cfg(git_dir), empty)
    assert HISTORY_UNTIL_KEY not in empty.state and empty.writes == 0

    missing = _Ledger("f" * 40, {})
    await history_bound.publish(_cfg(git_dir), missing)
    assert HISTORY_UNTIL_KEY not in missing.state

    class _Down(_Ledger):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, str]]:
            raise RuntimeError("no ClickHouse")

    await history_bound.publish(_cfg(git_dir), _Down(head, {}))


@pytest.mark.parametrize("history", ["local", "none"])
@pytest.mark.asyncio
async def test_a_host_without_the_mirror_directory_publishes_nothing_and_logs_no_warning(
    chain: tuple[str, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    history: str,
) -> None:
    """The mirror directory is not on this host, under either LOOM_GIT_HISTORY: no git
    is started, and the row is left as it was for a pass on a host that has the mirror,
    with nothing logged."""
    from server.code.app.index import gitrepo
    from server.settings import settings

    _, (_, _, head) = chain
    started: list[str] = []

    async def chain_of(git_dir: str, sha: str, limit: int) -> list[tuple[str, int]]:
        started.append(git_dir)
        raise AssertionError("git started on a host without the mirror")

    monkeypatch.setattr(gitrepo, "first_parent_times", chain_of)
    monkeypatch.setattr(settings, "git_history", history)
    repo = _Ledger(head, {head: _COMMITTED + 2 * 3600 + 5})
    with caplog.at_level("WARNING", logger="loom.code_index.history_bound"):
        await history_bound.publish(_cfg(str(tmp_path / "absent.git")), repo)
    assert started == [] and repo.writes == 0 and HISTORY_UNTIL_KEY not in repo.state
    assert caplog.records == []


@pytest.mark.asyncio
async def test_a_host_that_keeps_no_mirrors_publishes_from_the_directory_it_holds(
    chain: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOOM_GIT_HISTORY=none is about the host's history reads. The ingest pass clones
    and reads its mirror under either value, and the bound of the head it indexed is
    part of what it writes: the directory alone decides."""
    from server.settings import settings

    monkeypatch.setattr(settings, "git_history", "none")
    git_dir, (_, _, head) = chain
    landed = _COMMITTED + 2 * 3600 + 5
    repo = _Ledger(head, {head: landed})
    await history_bound.publish(_cfg(git_dir), repo)
    assert repo.state[HISTORY_UNTIL_KEY] == {"value": str(landed), "detail": head}


@pytest.mark.asyncio
async def test_a_stored_head_that_is_not_an_object_id_never_reaches_git(
    chain: tuple[str, list[str]], tmp_path: Path
) -> None:
    """The head comes from a state row. One that git would read as an option is
    refused before git runs: no row, and git writes nothing."""
    git_dir, _ = chain
    written = tmp_path / "written"
    repo = _Ledger(f"--output={written}", {})
    await history_bound.publish(_cfg(git_dir), repo)
    assert HISTORY_UNTIL_KEY not in repo.state and repo.writes == 0
    assert not written.exists()


@pytest.mark.asyncio
async def test_the_ingest_pass_publishes_the_bound_for_an_entry_with_no_ready_flip_owed(
    chain: tuple[str, list[str]],
) -> None:
    """The entry is not self-service, so the post-steps end before the ready flip: the
    row is written all the same."""
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass

    git_dir, (_, _, head) = chain
    repo = _Ledger(head, {head: _COMMITTED + 2 * 3600 + 5})
    plan = RepoPass(cfg=_cfg(git_dir), repo=repo, head=head, watermark=head, self_service=False)
    await ingest_pass._post_steps(plan, CodeIngestResult())
    assert repo.state[HISTORY_UNTIL_KEY] == {
        "value": str(_COMMITTED + 2 * 3600 + 5),
        "detail": head,
    }


_SRC, _TEST, _LATER_TEST = "src/quota.py", "tests/test_quota.py", "tests/test_later.py"


class _Checkout(CodeRepo):
    """The real ledger, state and test-map statements over a kept store; the legs of
    the graph-statistics pass that are not the test map have nothing to do. The pass
    publishes the bound and then mines: a replica behind that write would serve the
    pair read unbounded, so the read asks for sequential consistency."""

    async def pr_file_pairs(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        assert sequential_reads_active(), "the pair read can lag the bound just published"
        return await super().pr_file_pairs(org, ns, **kw)

    async def live_file_hashes(self, org: str, ns: str) -> dict[str, str]:
        return {_SRC: "h", _TEST: "h"}

    async def include_edges(self, org: str, ns: str) -> list[tuple[str, str]]:
        return []


@local
@pytest.mark.asyncio
async def test_the_test_map_leg_mines_inside_the_head_and_retires_what_it_no_longer_yields(
    chain: tuple[str, list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changes 1 and 2 touch a source file and its test; changes 3 and 4, merged later,
    touch the source file and the test of a later fix. A pass at the tip maps both
    tests. The index is then placed at change 2's commit: the pass resolves the bound
    for that head before it mines, so the later test is not mined again, and the row
    it holds is retired. Back at the tip the row returns. A ledger that fills the pair
    read is read in part: at either head the pass adds what it read and retires nothing."""
    from server.code.store import index as code_index
    from server.code.workers import graph_stats

    git_dir, (second, third, fourth) = chain
    store = tmp_path / "store"
    store.mkdir()
    ch = clickhouse_local.KeptCH(
        store,
        clickhouse_local.ddl("code_pr_history"),
        clickhouse_local.ddl("code_index_state"),
        clickhouse_local.ddl("code_test_map"),
    )
    repo = _Checkout(ch)
    ledger = [
        (1, "e" * 40, _COMMITTED - 3600, _TEST),
        (2, second, _COMMITTED + 1, _TEST),
        (3, third, _COMMITTED + 3601, _LATER_TEST),
        (4, fourth, _COMMITTED + 7201, _LATER_TEST),
    ]
    await ch.insert(
        "loom.code_pr_history",
        [
            {
                "org": ORG,
                "namespace": NS,
                "pr_number": number,
                "files": [_SRC, test],
                "merge_commit_sha": sha,
                "merged_at": merged,
            }
            for number, sha, merged, test in ledger
        ],
    )

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    # the symbol statistics and their summaries are not this test's subject
    monkeypatch.setattr(graph_stats, "_write_symbol_stats", nothing)
    monkeypatch.setattr(graph_stats, "_publish_summaries", nothing)

    async def mapped_at(head: str) -> tuple[set[tuple[str, str]], set[str], int]:
        """After a pass with the index at `head`: the live co-change pairs, the tests
        `code.test_gate` reads for the source file, and the rows the pass counted."""
        await repo.set_state(ORG, NS, "git_head", head)
        result = graph_stats.CodeGraphStatsResult()
        await graph_stats._run_repo(_cfg(git_dir), result)
        served = {r["test_path"] for r in await repo.test_map_for(ORG, NS, [_SRC])}
        return await repo.live_test_pairs(ORG, NS, "pr_cooccurrence"), served, result.test_map_rows

    # one path-convention row for the test named after the source file, plus the pairs
    assert await mapped_at(fourth) == (
        {(_SRC, _TEST), (_SRC, _LATER_TEST)},
        {_TEST, _LATER_TEST},
        3,
    )
    assert await mapped_at(second) == ({(_SRC, _TEST)}, {_TEST}, 2)
    assert await mapped_at(fourth) == (
        {(_SRC, _TEST), (_SRC, _LATER_TEST)},
        {_TEST, _LATER_TEST},
        3,
    )
    monkeypatch.setattr(graph_stats, "_CO_CHANGE_PAIRS", 1)
    for head in (fourth, second):
        assert await mapped_at(head) == (
            {(_SRC, _TEST), (_SRC, _LATER_TEST)},
            {_TEST, _LATER_TEST},
            2,
        )
