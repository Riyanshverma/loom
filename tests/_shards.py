"""Split a test run into parts that run on separate machines.

`LOOM_TEST_SHARD=k/n` runs the k-th of n parts of the test files under the paths
pytest was given; `tests/conftest.py` calls `ignored` from `pytest_ignore_collect`,
so a part imports and collects only its own files, and `deselect` drops what a file
or node id named on the command line still brought in. A part holds whole files, so a
module-scoped fixture is built once, in one part.

A file under a path pytest's `--ignore` names is left out of the split, as pytest leaves
it out of the run. Files are dealt heaviest first to the lightest part. A file's weight
is the seconds `tests/shard_weights.json` records for it; a file it does not list weighs
its test functions times the seconds a recorded test function takes on average (one
second each when nothing is recorded). The weights only balance the parts: every process
given the same files and weights computes the same split, and each file lands in
exactly one part. `python -m tests._shards <junit xml>...` merges a run's JUnit
reports into the weights: the seconds of each file the reports name, the recorded
seconds of the rest, and no entry for a file that no longer exists. A run of one
suite, or one with a part that wrote no report, therefore keeps the other files'
weights.

`LOOM_TEST_SHARD_WEIGHTS` names another weights file, relative to the checkout, for
parts whose files take other seconds than the integration parts': the Postgres storage
parts read and merge `tests/shard_weights_postgres.json`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEIGHTS = ROOT / "tests" / "shard_weights.json"
_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+test", re.MULTILINE)
_SKIP_DIRS = {"__pycache__", "node_modules"}


def parse(spec: str) -> tuple[int, int]:
    """`"k/n"` as `(k, n)`, 1 <= k <= n; anything else is a ValueError."""
    index, sep, count = spec.partition("/")
    if not sep or not index.isdecimal() or not count.isdecimal():
        raise ValueError(f"LOOM_TEST_SHARD={spec!r} is not k/n")
    k, n = int(index), int(count)
    if not 1 <= k <= n:
        raise ValueError(f"LOOM_TEST_SHARD={spec!r}: k must be between 1 and n")
    return k, n


def weights_file() -> Path:
    """The weights a split reads and a merge rewrites: the file LOOM_TEST_SHARD_WEIGHTS
    names, else `WEIGHTS`."""
    name = os.environ.get("LOOM_TEST_SHARD_WEIGHTS", "")
    return ROOT / name if name else WEIGHTS


def assign(weights: Mapping[str, float], parts: int) -> dict[str, int]:
    """Each file's part, 1-based: heaviest first, to the lightest part so far
    (ties to the lower part, files of equal weight in name order)."""
    load = [0.0] * parts
    out: dict[str, int] = {}
    for name in sorted(weights, key=lambda f: (-weights[f], f)):
        part = load.index(min(load))
        load[part] += weights[name]
        out[name] = part + 1
    return out


def weigh(sources: dict[str, str], recorded: dict[str, float]) -> dict[str, float]:
    """Each file's weight: its recorded seconds, else its test functions times the
    recorded seconds per test function."""
    tests = {name: max(1, len(_TEST_DEF.findall(src))) for name, src in sources.items()}
    known = [name for name in sources if name in recorded]
    per_test = sum(recorded[n] for n in known) / sum(tests[n] for n in known) if known else 1.0
    return {name: recorded.get(name, tests[name] * per_test) for name in sources}


def test_files(paths: list[Path]) -> list[Path]:
    """The test modules under `paths`, as pytest's default `test_*.py` and
    `*_test.py` patterns name them."""
    out: set[Path] = set()
    for path in paths:
        if path.is_file():
            out.add(path.resolve())
            continue
        for found in path.rglob("*.py"):
            if _SKIP_DIRS.intersection(found.parts) or any(
                p.startswith(".") for p in found.relative_to(path).parts
            ):
                continue
            if _is_test_module(found):
                out.add(found.resolve())
    return sorted(out)


def file_weights(
    args: list[Path], ignore_paths: tuple[Path, ...], seconds_file: Path
) -> dict[str, float]:
    """The weight of each test file under `args` that no path of `ignore_paths` holds, by
    the seconds `seconds_file` lists: what a split deals, and what the check of each job's
    limit weighs (`tests/unit/test_test_shards.py`)."""
    files = [f for f in test_files(args) if not any(f.is_relative_to(p) for p in ignore_paths)]
    sources = {_name(f): f.read_text(encoding="utf-8", errors="replace") for f in files}
    return weigh(sources, json.loads(seconds_file.read_text()))


class Split:
    """The files of the requested part, worked out once per session (`requested`)."""

    def __init__(
        self, k: int, n: int, args: list[Path], ignore_paths: tuple[Path, ...] = ()
    ) -> None:
        part = assign(file_weights(args, ignore_paths, weights_file()), n)
        self.walked = set(part)
        self.kept = {name for name, p in part.items() if p == k}
        self.first = k == 1

    def ignores(self, path: Path) -> bool:
        return _is_test_module(path) and not self.keeps(_name(path.resolve()))

    def keeps(self, name: str) -> bool:
        if name not in self.walked:
            # A test file the walk did not find runs in part 1, so it still runs once.
            return self.first
        return name in self.kept


_SPLIT = pytest.StashKey[Split]()


def requested(config: pytest.Config) -> Split | None:
    """The split LOOM_TEST_SHARD asks for, built once per session; None without one."""
    spec = os.environ.get("LOOM_TEST_SHARD", "")
    if not spec:
        return None
    try:
        k, n = parse(spec)
    except ValueError as e:
        raise pytest.UsageError(str(e)) from e
    if _SPLIT not in config.stash:
        args = [Path(a.split("::", 1)[0]).resolve() for a in config.args]
        ignore_paths = tuple(Path(p).resolve() for p in config.getoption("ignore") or [])
        config.stash[_SPLIT] = Split(k, n, args, ignore_paths)
    return config.stash[_SPLIT]


def ignored(path: Path, config: pytest.Config) -> bool | None:
    """True for a test file outside the requested part; None (no opinion) otherwise."""
    split = requested(config)
    return True if split is not None and split.ignores(path) else None


def deselect(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Drop the items of files outside the requested part that collection still
    reached: pytest asks `pytest_ignore_collect` only about paths it walks to, not
    about a file or node id named on the command line."""
    split = requested(config)
    if split is None:
        return
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        (kept if split.keeps(_name(item.path.resolve())) else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def _is_test_module(path: Path) -> bool:
    """pytest's default `python_files`: `test_*.py` and `*_test.py`."""
    return path.suffix == ".py" and (
        path.name.startswith("test_") or path.name.endswith("_test.py")
    )


def _name(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def record(reports: list[Path]) -> dict[str, float]:
    """Seconds per test file, summed over the test cases of JUnit `reports`."""
    seconds: dict[str, float] = defaultdict(float)
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):
            name = _module_file(case.get("classname", ""))
            if name:
                seconds[name] += float(case.get("time") or 0.0)
    return {name: round(s, 2) for name, s in sorted(seconds.items())}


def _module_file(classname: str) -> str | None:
    """`tests.unit.test_x` or `tests.unit.test_x.TestY` as `tests/unit/test_x.py`."""
    parts = classname.split(".")
    while parts:
        candidate = "/".join(parts) + ".py"
        if (ROOT / candidate).is_file():
            return candidate
        parts.pop()
    return None


def merge(recorded: Mapping[str, float], measured: Mapping[str, float]) -> dict[str, float]:
    """The weights after a run, in name order: the `measured` seconds of the files
    its reports name, the `recorded` seconds of the rest, and no entry for a file
    that no longer exists."""
    merged = {**recorded, **measured}
    return {name: merged[name] for name in sorted(merged) if (ROOT / name).is_file()}


def rewrite(reports: list[Path]) -> None:
    """Merge the seconds of JUnit `reports` into the weights file (`weights_file()`)."""
    weights = weights_file()
    merged = merge(json.loads(weights.read_text()), record(reports))
    weights.write_text(json.dumps(merged, indent=2) + "\n")


if __name__ == "__main__":
    if not sys.argv[1:]:
        sys.exit("usage: python -m tests._shards <junit xml>...")
    rewrite([Path(p) for p in sys.argv[1:]])
