"""A test run's split into parts (`tests/_shards.py`)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests import _shards


@pytest.mark.parametrize(("spec", "want"), [("1/1", (1, 1)), ("2/4", (2, 4)), ("4/4", (4, 4))])
def test_a_shard_spec_reads_as_index_and_count(spec: str, want: tuple[int, int]) -> None:
    assert _shards.parse(spec) == want


@pytest.mark.parametrize("spec", ["0/4", "5/4", "4", "a/b", "1/", "/4", "-1/4", "1/0", "²/4"])
def test_a_malformed_or_out_of_range_spec_is_refused(spec: str) -> None:
    with pytest.raises(ValueError, match="LOOM_TEST_SHARD"):
        _shards.parse(spec)


@pytest.mark.parametrize("n", [4, 6])
def test_every_file_lands_in_exactly_one_part_and_the_parts_are_within_one_file(n: int) -> None:
    weights = {f"tests/integration/test_{i:03d}.py": (i * 37) % 50 + 1 for i in range(200)}
    part = _shards.assign(weights, n)
    assert part.keys() == weights.keys()
    assert set(part.values()) == set(range(1, n + 1))
    load = [sum(w for f, w in weights.items() if part[f] == k) for k in range(1, n + 1)]
    assert max(load) - min(load) <= max(weights.values())


def test_the_split_depends_only_on_the_files_and_their_weights() -> None:
    weights = {"b.py": 5, "a.py": 5, "c.py": 9, "d.py": 1}
    reordered = dict(reversed(list(weights.items())))
    assert (
        _shards.assign(weights, 2)
        == _shards.assign(reordered, 2)
        == {
            "c.py": 1,
            "a.py": 2,
            "b.py": 2,
            "d.py": 1,
        }
    )


def test_a_file_weighs_its_recorded_seconds_else_its_tests_at_the_recorded_rate() -> None:
    files = {
        "a.py": "def test_one(): ...\nasync def test_two(): ...\n",
        "b.py": "def test_one(): ...\n",
        "c.py": "def test_one(): ...\ndef test_two(): ...\ndef test_three(): ...\n",
        "d.py": "def helper(): ...\n",
    }
    # 12 s over a.py's and b.py's three tests: 4 s a test for the files with no record.
    weights = _shards.weigh(files, {"a.py": 10.0, "b.py": 2.0})
    assert weights == {"a.py": 10.0, "b.py": 2.0, "c.py": 12.0, "d.py": 4.0}


def test_with_nothing_recorded_a_file_weighs_its_test_count() -> None:
    files = {"a.py": "def test_one(): ...\ndef test_two(): ...\n", "b.py": "x = 1\n"}
    assert _shards.weigh(files, {}) == {"a.py": 2.0, "b.py": 1.0}


def _tree(root: Path) -> list[Path]:
    names = [
        "test_a.py",
        "test_b.py",
        "sub/test_c.py",
        "sub/c_test.py",
        "helper.py",
        "__pycache__/test_old.py",
        ".hidden/test_h.py",
    ]
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("def test_one(): ...\n")
    return [root / n for n in names]


def test_the_walk_finds_the_test_modules_pytest_collects(tmp_path: Path) -> None:
    _tree(tmp_path)
    found = {p.relative_to(tmp_path).as_posix() for p in _shards.test_files([tmp_path])}
    assert found == {"test_a.py", "test_b.py", "sub/test_c.py", "sub/c_test.py"}


@pytest.mark.parametrize("n", [1, 2, 3, 4, 6])
def test_the_parts_collect_every_test_file_exactly_once(tmp_path: Path, n: int) -> None:
    _tree(tmp_path)
    files = _shards.test_files([tmp_path])
    kept: list[Path] = []
    for k in range(1, n + 1):
        split = _shards.Split(k, n, [tmp_path])
        kept += [f for f in files if not split.ignores(f)]
    assert sorted(kept) == sorted(files)


def test_a_test_file_the_walk_missed_runs_in_part_one(tmp_path: Path) -> None:
    _tree(tmp_path / "tree")
    stray = tmp_path / "elsewhere" / "test_stray.py"
    stray.parent.mkdir()
    stray.write_text("def test_one(): ...\n")
    assert [_shards.Split(k, 3, [tmp_path / "tree"]).ignores(stray) for k in (1, 2, 3)] == [
        False,
        True,
        True,
    ]


def test_a_split_deals_by_the_weights_file_the_environment_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a part ignores LOOM_TEST_SHARD_WEIGHTS and deals by the committed
    weights of another suite's run."""
    names = ["test_a.py", "test_b.py", "test_c.py"]
    for name in names:
        (tmp_path / name).write_text("def test_one(): ...\n")
    weights = tmp_path / "weights.json"
    seconds = {"test_a.py": 1.0, "test_b.py": 1.0, "test_c.py": 10.0}
    weights.write_text(json.dumps({(tmp_path / n).as_posix(): s for n, s in seconds.items()}))

    def first_part() -> list[str]:
        split = _shards.Split(1, 2, [tmp_path])
        return [n for n in names if not split.ignores(tmp_path / n)]

    # The committed weights do not list these files: one test each, a and c in part 1.
    monkeypatch.delenv("LOOM_TEST_SHARD_WEIGHTS", raising=False)
    assert first_part() == ["test_a.py", "test_c.py"]
    monkeypatch.setenv("LOOM_TEST_SHARD_WEIGHTS", str(weights))
    assert first_part() == ["test_c.py"]


def test_a_module_that_is_not_a_test_file_is_never_ignored(tmp_path: Path) -> None:
    _tree(tmp_path)
    split = _shards.Split(2, 2, [tmp_path])
    assert not split.ignores(tmp_path / "helper.py")
    assert not split.ignores(tmp_path / "sub")


def test_a_bad_shard_spec_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_TEST_SHARD", "5/4")
    with pytest.raises(pytest.UsageError, match="LOOM_TEST_SHARD"):
        _shards.ignored(Path("tests/unit/test_x.py"), None)  # type: ignore[arg-type]


def test_without_a_shard_nothing_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_TEST_SHARD", raising=False)
    assert _shards.ignored(Path("tests/unit/test_x.py"), None) is None  # type: ignore[arg-type]


def test_the_weights_are_seconds_per_file_from_junit_reports(tmp_path: Path) -> None:
    report = tmp_path / "unit.xml"
    report.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.unit.test_test_shards" name="a" time="1.5"/>'
        '<testcase classname="tests.unit.test_test_shards" name="b" time="0.25"/>'
        '<testcase classname="tests.unit.test_test_shards.TestK" name="c" time="2"/>'
        '<testcase classname="tests.unit.no_such_file" name="d" time="9"/>'
        "</testsuite></testsuites>"
    )
    assert _shards.record([report]) == {"tests/unit/test_test_shards.py": 3.75}


# Two test files of this repository and one name that is no file of it.
_HERE = "tests/unit/test_test_shards.py"
_OTHER = "tests/unit/test_request_ids.py"
_GONE = "tests/unit/test_no_such_file.py"


def test_a_run_replaces_the_seconds_of_the_files_its_reports_name() -> None:
    """Fails when a merge keeps the old seconds of a file the run measured."""
    assert _shards.merge({_HERE: 9.0}, {_HERE: 1.5}) == {_HERE: 1.5}


def test_a_run_keeps_the_seconds_of_the_files_its_reports_do_not_name() -> None:
    """Fails when a run of one suite, or one with a part that wrote no report, erases
    the weights of the files it did not run."""
    assert _shards.merge({_OTHER: 4.0}, {_HERE: 1.5}) == {_HERE: 1.5, _OTHER: 4.0}
    assert _shards.merge({_OTHER: 4.0}, {}) == {_OTHER: 4.0}


def test_a_run_drops_the_entry_of_a_file_that_no_longer_exists() -> None:
    """Fails when a deleted or renamed test file keeps its weight for good."""
    assert _shards.merge({_GONE: 30.0, _OTHER: 4.0}, {_HERE: 1.5}) == {_HERE: 1.5, _OTHER: 4.0}


def test_the_merged_weights_are_in_name_order() -> None:
    """Fails when a rewrite reorders the committed file, so its diff is not the run's."""
    assert list(_shards.merge({_HERE: 2.0}, {_OTHER: 1.0})) == [_OTHER, _HERE]
    assert list(_shards.merge({_OTHER: 1.0}, {_HERE: 2.0})) == [_OTHER, _HERE]


def test_the_command_merges_its_reports_into_the_weights_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the command writes only what its reports name."""
    weights = tmp_path / "shard_weights.json"
    weights.write_text(json.dumps({_HERE: 9.0, _GONE: 30.0, _OTHER: 4.0}))
    report = tmp_path / "junit-integration-1.xml"
    report.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.unit.test_test_shards" name="a" time="1.5"/>'
        "</testsuite></testsuites>"
    )
    monkeypatch.setattr(_shards, "WEIGHTS", weights)
    monkeypatch.delenv("LOOM_TEST_SHARD_WEIGHTS", raising=False)
    _shards.rewrite([report])
    assert weights.read_text() == json.dumps({_OTHER: 4.0, _HERE: 1.5}, indent=2) + "\n"


def test_the_command_merges_into_the_weights_file_the_environment_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the merge of the Postgres storage parts' reports writes the committed
    weights of the unit and integration parts instead of the file the variable names."""
    weights = tmp_path / "shard_weights_postgres.json"
    weights.write_text(json.dumps({_HERE: 9.0}))
    report = tmp_path / "junit-postgres-18-storage-1.xml"
    report.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.unit.test_test_shards" name="a" time="2.5"/>'
        "</testsuite></testsuites>"
    )
    # The default file, in place of the committed one, which a failing case would write.
    default = tmp_path / "shard_weights.json"
    default.write_text(json.dumps({_OTHER: 4.0}))
    monkeypatch.setattr(_shards, "WEIGHTS", default)
    monkeypatch.setenv("LOOM_TEST_SHARD_WEIGHTS", str(weights))
    _shards.rewrite([report])
    assert json.loads(weights.read_text()) == {_HERE: 2.5}
    assert json.loads(default.read_text()) == {_OTHER: 4.0}


def _jobs() -> dict[str, dict[str, Any]]:
    """The jobs of `ci.yml`, by job id."""
    return yaml.safe_load((_shards.ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def test_the_weights_job_runs_after_a_failed_part_and_not_in_a_cancelled_run() -> None:
    """Fails when the job is skipped after a failed part (no status function in its
    condition), or starts in a run a newer push cancelled (`always()`)."""
    job = _jobs()["shard-weights"]
    assert set(job["needs"]) == {"validate-ref", "unit", "integration", "integration-postgres"}
    assert job["if"] == "${{ !cancelled() && needs.validate-ref.result == 'success' }}"


def _collect(*args: str, shard: str | None, deselect_free: bool = False) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "LOOM_TEST_SHARD"}
    if shard:
        env["LOOM_TEST_SHARD"] = shard
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--co",
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            *args,
        ],
        cwd=_shards.ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # 5: the part holds no test of these paths.
    assert done.returncode in (0, 5), done.stdout[-2000:] + done.stderr[-2000:]
    if deselect_free:
        assert "deselected" not in done.stdout, done.stdout[-500:]
    return [line for line in done.stdout.splitlines() if "::" in line]


def test_files_and_node_ids_named_on_the_command_line_run_in_one_part_each() -> None:
    """pytest asks `pytest_ignore_collect` only about paths it walks to, so the
    conftest also deselects what an argument brought in from another part."""
    args = (
        "tests/unit/test_request_ids.py",
        "tests/unit/test_lemmatize.py",
        "tests/unit/test_test_shards.py::test_a_shard_spec_reads_as_index_and_count",
    )
    whole = _collect(*args, shard=None)
    parts = [_collect(*args, shard=f"{k}/2") for k in (1, 2)]
    assert sorted(parts[0] + parts[1]) == sorted(whole)
    assert parts[0] and parts[1]


def test_a_directory_argument_skips_the_other_parts_files_before_collecting_them() -> None:
    """Under a directory, `pytest_ignore_collect` keeps another part's files from being
    imported at all: nothing is collected only to be deselected."""
    tree = "tests/integration/same_key"
    whole = _collect(tree, shard=None)
    parts = [_collect(tree, shard=f"{k}/2", deselect_free=True) for k in (1, 2)]
    assert whole and parts[0] and parts[1]
    assert sorted(parts[0] + parts[1]) == sorted(whole)


def test_a_file_pytest_ignores_takes_no_share_of_a_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file pytest's `--ignore` leaves out still counts toward a part, which
    then finishes early since it does not run the file."""
    tree = "tests/integration/same_key"
    heavy, *rest = [
        f.relative_to(_shards.ROOT).as_posix() for f in _shards.test_files([_shards.ROOT / tree])
    ]
    weights = tmp_path / "weights.json"
    weights.write_text(json.dumps({heavy: 100.0, **dict.fromkeys(rest, 1.0)}))
    monkeypatch.setenv("LOOM_TEST_SHARD_WEIGHTS", str(weights))
    parts = [_collect(tree, f"--ignore={heavy}", shard=f"{k}/2") for k in (1, 2)]
    files = [{node.split("::")[0] for node in part} for part in parts]
    # Counted, the heavy file would fill part 1 and leave it nothing to run.
    assert files[0] and files[1]
    assert files[0] | files[1] == set(rest)


def _split_steps() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Each step of `ci.yml` that sets LOOM_TEST_SHARD, as (job id, job, step)."""
    return [
        (job_id, job, step)
        for job_id, job in _jobs().items()
        for step in job.get("steps", [])
        if step.get("env", {}).get("LOOM_TEST_SHARD")
    ]


def _numbered_parts(job: dict[str, Any]) -> list[int]:
    return [int(p) for p in job["strategy"]["matrix"]["part"] if str(p).isdecimal()]


def test_a_job_split_by_its_parts_runs_every_share() -> None:
    """Fails when a job's LOOM_TEST_SHARD count and its numbered matrix parts disagree: a
    part past the count is refused, and a share that no part runs is never tested. Fails too
    when the step that combines the unit parts' coverage data for the changed-line report
    lists another count: the report then leaves out a part's lines, or the step fails on a
    part that does not exist."""
    steps = _split_steps()
    # The script lines of the changed-line report's job: a comment that holds the list is
    # not one of them.
    combine = [
        line.strip()
        for step in _jobs()["python-patch-coverage"]["steps"]
        for line in str(step.get("run", "")).splitlines()
    ]
    for _, job, step in steps:
        count = str(step["env"]["LOOM_TEST_SHARD"]).removeprefix("${{ matrix.part }}/")
        parts = _numbered_parts(job)
        if count == "${{ strategy.job-total }}":
            # The job total is the part count only where the numbered parts are the whole matrix.
            matrix = job["strategy"]["matrix"]
            assert list(matrix) == ["part"] and len(parts) == len(matrix["part"]), job["name"]
            n = len(parts)
            assert f"parts=(.coverage.unit-{{1..{n}}})" in combine, "the report's part list"
        else:
            n = int(count)
            assert f"of {n}" in job["name"]
        assert sorted(parts) == list(range(1, n + 1)), job["name"]
    jobs = sorted(job_id for job_id, _, _ in steps)
    assert jobs == ["integration", "integration-postgres", "unit"]


# For each job that splits its files (LOOM_TEST_SHARD): the most minutes of recorded seconds
# its heaviest part may hold, and the limit (`timeout-minutes`) that bound is sized for.
# - unit: four workers collect a part in about 0.12 of its recorded seconds and run it in
#   about 0.6 of them, after the setup: a part of 40 minutes takes about 32 of the limit's 40.
# - integration: one process takes about 1.33 times a part's recorded seconds, after about
#   3 minutes of setup: a part of 36 minutes takes about 51 of the limit's 60, and the 9
#   left are for part 2, which also runs the governance outbox file against a second server.
# - integration-postgres: one process takes about 1.3 times a part's recorded seconds: a part
#   of 50 minutes takes about 65 of the limit's 120, before the setup, the reconcile drills
#   and part 1's steps (the cases without the latch and the durability drills).
_FIT = {"unit": (40, 40), "integration": (36, 60), "integration-postgres": (50, 120)}


def _part_limit(job: dict[str, Any]) -> int:
    """The `timeout-minutes` of a numbered part: the number, or the second one of an
    expression that gives the isolation part another."""
    limit = str(job["timeout-minutes"])
    numbered = re.fullmatch(r"\$\{\{ matrix\.part == 'isolation' && \d+ \|\| (\d+) \}\}", limit)
    return int(numbered.group(1) if numbered else limit)


def _heaviest(weights: Mapping[str, float], parts: int) -> float:
    """The seconds of the heaviest of `parts` parts of `weights`."""
    load = [0.0] * parts
    for name, part in _shards.assign(weights, parts).items():
        load[part - 1] += weights[name]
    return max(load)


def _misfits(
    job: str, weights: Mapping[str, float], parts: int, limit: int, fit: tuple[int, int]
) -> list[str]:
    """What keeps `job`, which splits `weights` into `parts` parts under a limit of `limit`
    minutes, from ending inside that limit, by its `fit` (an entry of `_FIT`); empty when
    nothing does."""
    bound, sized_for = fit
    said = []
    if limit < sized_for:
        said.append(
            f"{job}: a part's limit is {limit} minutes and its bound of {bound} minutes of "
            f"recorded seconds is sized for {sized_for}. Raise timeout-minutes in "
            ".github/workflows/ci.yml, or size the bound in _FIT for the limit."
        )
    heaviest = _heaviest(weights, parts)
    if heaviest > bound * 60:
        alone = max(weights, key=lambda name: weights[name])
        if weights[alone] > bound * 60:
            fix = (
                f"no part count fits, since {alone} alone holds {weights[alone] / 60:.1f} "
                "minutes. Split that file."
            )
        else:
            fits = next(
                n for n in range(parts + 1, len(weights) + 1) if _heaviest(weights, n) <= bound * 60
            )
            fix = (
                f"{fits} parts fit. Write that count in the job's matrix.part in "
                ".github/workflows/ci.yml and in each place the comment beside it names."
            )
        said.append(
            f"{job}: the heaviest of its {parts} parts holds {heaviest / 60:.1f} minutes of "
            f"recorded seconds and its bound is {bound}: {fix}"
        )
    return said


def test_the_heaviest_part_of_each_split_job_ends_inside_the_jobs_limit() -> None:
    """Fails when the test files a job splits outgrow its parts, so that a part is cancelled
    at the job's limit and reports nothing: the heaviest part's recorded seconds pass the
    job's bound (`_FIT`), or the limit is set below the one the bound is sized for."""
    steps = _split_steps()
    assert sorted(job_id for job_id, _, _ in steps) == sorted(_FIT), "one _FIT entry for each split"
    said = []
    for job_id, job, step in steps:
        # The paths pytest is given and the ones it ignores, as `_shards.requested` reads them.
        tokens = str(step["run"]).split()
        args = [_shards.ROOT / t.split("::", 1)[0] for t in tokens if t.startswith("tests/")]
        ignored = tuple(
            _shards.ROOT / t.removeprefix("--ignore=") for t in tokens if t.startswith("--ignore=")
        )
        name = step["env"].get("LOOM_TEST_SHARD_WEIGHTS", "")
        seconds = _shards.ROOT / name if name else _shards.WEIGHTS
        weights = _shards.file_weights(args, ignored, seconds)
        assert weights, f"{job_id}: the step's run text names no test file"
        said += _misfits(job_id, weights, len(_numbered_parts(job)), _part_limit(job), _FIT[job_id])
    assert not said, "\n".join(said)


def test_a_part_over_its_bound_and_a_limit_under_the_bounds_are_reported(tmp_path: Path) -> None:
    """Fails when the check of the jobs' limits passes a split whose heaviest part is over
    its bound, or a limit below the one the bound is sized for."""
    seconds = {"test_a.py": 150.0, "test_b.py": 120.0, "test_c.py": 120.0, "test_d.py": 90.0}
    for name in seconds:
        (tmp_path / name).write_text("def test_one(): ...\n")
    recorded = tmp_path / "weights.json"
    recorded.write_text(json.dumps({(tmp_path / n).as_posix(): s for n, s in seconds.items()}))
    weights = _shards.file_weights([tmp_path], (), recorded)
    where = (
        "Write that count in the job's matrix.part in .github/workflows/ci.yml and in each "
        "place the comment beside it names."
    )
    # Two parts hold 240 s each and three hold 150, 210 and 120: four are the fewest whose
    # heaviest is within 180 s.
    assert _misfits("unit", weights, 2, 40, (3, 40)) == [
        "unit: the heaviest of its 2 parts holds 4.0 minutes of recorded seconds and its bound "
        f"is 3: 4 parts fit. {where}"
    ]
    assert _misfits("unit", weights, 4, 40, (3, 40)) == []
    assert _misfits("unit", weights, 2, 40, (2, 40)) == [
        "unit: the heaviest of its 2 parts holds 4.0 minutes of recorded seconds and its bound "
        f"is 2: no part count fits, since {(tmp_path / 'test_a.py').as_posix()} alone holds 2.5 "
        "minutes. Split that file."
    ]
    assert _misfits("unit", weights, 4, 30, (3, 40)) == [
        "unit: a part's limit is 30 minutes and its bound of 3 minutes of recorded seconds is "
        "sized for 40. Raise timeout-minutes in .github/workflows/ci.yml, or size the bound in "
        "_FIT for the limit."
    ]


@pytest.mark.parametrize("weights_name", ["shard_weights.json", "shard_weights_postgres.json"])
def test_the_committed_weights_are_seconds_per_test_file(weights_name: str) -> None:
    weights = json.loads((_shards.ROOT / "tests" / weights_name).read_text())
    assert weights, (
        f"regenerate with LOOM_TEST_SHARD_WEIGHTS=tests/{weights_name} "
        "python -m tests._shards <junit xml>..."
    )
    assert all(name.startswith("tests/") and name.endswith(".py") for name in weights)
    assert all(isinstance(s, int | float) and s >= 0 for s in weights.values())
