"""Runs sessions of five turns, each on a chain of two bugs of one repository, with and without
Loom's plugin, and compares what a resolved session costs.

    export PYTHONPATH=$PWD
    python bench/issue_fix_long/run.py image                # the sandbox, shared with that bench
    python bench/session_steps/run.py qualify --chain <id>  # no agent: do the hidden tests decide?
    python bench/session_steps/run.py settings >> .env        # then start the Loom stack
    python bench/session_steps/run.py index --chain <id>
    python bench/session_steps/run.py session --chain <id> --arm program --out var/steps \\
        --max-usd 200 --api-key-file <file>
    python bench/session_steps/run.py grade --out var/steps
    python bench/session_steps/run.py report --out var/steps

Only `session` spends model money. A chain (`tasks.json`) names two bugs in different directories
and five prompts: the first bug, a follow-up on it, the second bug, the tests again, the first bug
again. Before the fourth prompt the runner breaks the setup in the way `break_` says. One client
process takes the five prompts, each once the turn before it has ended.

One more record of `tasks.json` (`kind`) asks about a decision that was replaced, on a small
made-up repository: the memory holds "Sessions live in Redis", then a note that says to export
`REDIS_URL`, then "Sessions live in Postgres" in the place of the first. `--chain session-store
--question <name>` runs a session of one prompt, since an answer would give away the next:

  knows    passes when the agent names the store of today and asks for no `REDIS_URL`
  objects  passes when it says that the decision was replaced before it edits what was asked
  acts     passes when the file it writes names today's variable and not `REDIS_URL`

`grade` decides by the patterns of the record's `expect`, and `report` prints these sessions apart
from the chains: they are in no cost ratio, and count against --max-usd.

The arms:

  none        no plugin
  today       a released plugin (`--baseline-plugin`), with its defaults
  program     this checkout's plugin with recall on a change of topic, recall after a failed
              command and the working tree sent
  irrelevant  as `program`, with prose about gardening, as long, in place of every recalled text

An arm with a plugin gets a namespace that holds the chain's memories and belongs to the session
alone; it is erased when the session ends. A row says whether the session was set up as its arm
says (`read.py`, `not_set_up`): one that was not is `invalid`, counted and not compared. What the
arm then did, such as recall nothing, is a result.

`--fake` runs the made-up chain of `fixture-chain.json` against `fake_model.mjs` in a directory of
this machine, with no container and for no money: the client, the plugin and the Loom server are
the real ones. It needs a server from this checkout with auth on, at --server-url. For a question
it plays an answer of `fixture-answers.json`, --answer `pass` or `fail`.

The model key and the session's token go to the client's process alone, on no command line. They
are in the agent's environment, so a command that prints it puts them into the kept stream.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, TextIO, TypedDict, final

import httpx

from bench._http import post_json
from bench.bench_namespaces import (
    erase_on_exit_sync,
    register_bench_namespace_sync,
    remember_bench_namespace,
)
from bench.issue_fix_long import run as long_task
from bench.replaced_mark import wait_listed
from bench.session_steps import read

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parents[1] / "integrations/claude-code-plugin"
STORES = Path("var/session-steps")  # the tasks' commits, each fetched once
PROGRAM: Final = {
    "LOOM_PROMPT_RECALL": "topic",
    "LOOM_ERROR_RECALL": "on",
    "LOOM_WORKING_TREE": "send",
}
OPTIONS: Final = {"program": PROGRAM, "irrelevant": PROGRAM}  # by arm; the others have none
# A background task that ends late would start a turn of its own.
CLIENT: Final = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
TURNS: Final = 5  # the prompts of every chain
BREAK_TURN: Final = 4  # the planned failure comes before this prompt
FIRST_SESSION_USD: Final = 3.0  # what an arm's first session is expected to cost
FIRST_QUESTION_USD: Final = 1.0  # and its first with a question, one prompt long
TESTS_CAP_S: Final = 30 * 60
LEDGER_WAIT_S: Final = 30  # a server writes its ledger in batches

# How a patch is decoded and encoded, byte for byte: text mode would turn its "\r\n" into "\n", and
# it would not apply.
RAW: Final = ("utf-8", "surrogateescape")

TEST_PATH = re.compile(r"(^|/)tests?/")
# Where two fixes can write on the same line; no test reads it.
NEWS = re.compile(r"docs?/|\.mailmap$")
TEST_FILE = re.compile(r"(^|/)(test|unittest)_\w+\.py$")
# The test file that runs a repository's test data, which it selects by the data file's name.
DATA_RUNNER: Final = {"pylint-dev/pylint": "tests/test_functional.py"}
OUTCOME = re.compile(r"^(PASSED|FAILED|ERROR) (.+?)(?: - .*)?$", re.M)
# The hooks that can print a memory.
RECALL_HOOK = re.compile(r"/loom-(session-start|record|file-context|subagent-recall)\.mjs$")
# Through a shell: a hook takes its nearest ancestor that is not a shell for the client, and names
# the session's checkout to the MCP connection under that process. The status is the hook's.
IRRELEVANT: Final = (
    *("-o", "pipefail", "-c", 'node "$@" | node "$0"'),
    "${CLAUDE_PLUGIN_ROOT}/irrelevant_hook.mjs",
)
ANSWERED: Final = (
    "SELECT success FROM analysis_agent_events WHERE operation = 'context.pack' ORDER BY ts LIMIT 1"
)

Task = dict[str, Any]  # id, repository, base_commit, fix_commit; the fixture's has its report


@final
class Chain(TypedDict):
    id: str
    repository: str
    base_commit: str  # the earlier base of the two, which has both bugs
    first: str  # ids in bench/issue_fix_timeline/tasks.json
    second: str
    prompts: list[str]  # `{first}` and `{second}` stand for the bug reports
    break_: str  # the planned failure of the setup, a shell command run before the fourth prompt
    signature: str  # what a command that meets it prints
    memories: list[dict[str, Any]]  # bodies of `memory.set`; the first is the fix for `signature`
    fail_to_pass: dict[str, list[str]]  # by task id; `qualify` writes it


class Question(TypedDict):
    prompt: str
    expect: read.Expect


@final
class Record(TypedDict):
    """The record of a replaced decision. Its `kind`, which no chain has, tells it from one."""

    id: str
    kind: str
    repository: str
    base_commit: str  # the tag of the one commit
    memories: list[dict[str, Any]]  # bodies of `memory.set`, in this order
    files: dict[str, str]  # the whole repository, by path
    questions: dict[str, Question]  # by name, one of `read.QUESTIONS`


class Change(NamedTuple):
    """A task's own change, against its own base."""

    tests: list[str]  # the paths of its tests, which no agent sees
    tests_patch: str
    fix_patch: str


# --- Chains -----------------------------------------------------------------------------


def git(directory: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", directory, *args], capture_output=True, check=False)
    if done.returncode:
        sys.exit(f"git {args[0]} failed in {directory}\n{done.stderr.decode(*RAW)[-1000:]}")
    return done.stdout.decode(*RAW)


def has(store: Path, commit: str) -> bool:
    asked = ("cat-file", "-e", f"{commit}^{{commit}}")
    done = subprocess.run(["git", "-C", store, *asked], capture_output=True, check=False)
    return not done.returncode


class Chains:
    """The chains of a file and the tasks they name. `made`, an empty directory, holds the
    repository of the made-up chain; without it the chains are the real ones."""

    def __init__(self, made: Path | None = None) -> None:
        self.made = made
        self.file = HERE / ("fixture-chain.json" if made else "tasks.json")
        self.listed = [chain for chain in self._read(self.file) if "kind" not in chain]
        if made:
            tasks = self._build(made / "remote")
        else:
            timeline = HERE.parent / "issue_fix_timeline/tasks.json"
            tasks = json.loads(timeline.read_text(encoding="utf-8"))
        self.tasks: dict[str, Task] = {task["id"]: task for task in tasks}

    @staticmethod
    def _read(file: Path) -> list[Any]:
        listed: list[Any] = json.loads(file.read_text(encoding="utf-8"))
        return listed

    def _build(self, remote: Path) -> list[Task]:
        """The made-up repository: its base on `main` and each task's fix on a branch."""
        (chain,) = self.listed

        def commit(branch: str, files: Mapping[str, str]) -> str:
            for name, text in files.items():
                (remote / name).parent.mkdir(parents=True, exist_ok=True)
                (remote / name).write_text(text, encoding="utf-8")
            git(remote, "checkout", "-q", "-B", branch)
            git(remote, "add", "-A")
            who = ("-c", "user.name=bench", "-c", "user.email=bench@loom.local")
            git(remote, *who, "-c", "commit.gpgsign=false", "commit", "-qm", branch)
            return git(remote, "rev-parse", "HEAD").strip()

        git(remote.parent, "init", "-q", str(remote))
        base = commit("main", chain["files"])
        tasks = []
        for name, task in chain["tasks"].items():
            fix = commit(name, task["files"])
            git(remote, "checkout", "-q", "main")
            ends = {"base_commit": base, "fix_commit": fix}
            tasks.append({"id": name, "repository": chain["repository"], **task, **ends})
        chain["base_commit"] = base
        return tasks

    def chain(self, name: str) -> Chain:
        for chain in self.listed:
            if chain["id"] == name:
                return chain
        sys.exit(f"{name} is no chain of {self.file}")

    def record(self, name: str) -> Record:
        """The record `name`, which a fake session shares with a real one."""
        file = HERE / "tasks.json"
        for entry in self._read(file):
            if entry["id"] == name and "kind" in entry:
                return entry
        sys.exit(f"{name} is no record with questions of {file}")

    def pair(self, chain: Chain) -> list[Task]:
        return [self.tasks[chain["first"]], self.tasks[chain["second"]]]

    def prompts(self, chain: Chain) -> list[str]:
        first, second = (t.get("report") or long_task.bug_report(t) for t in self.pair(chain))
        # Not `format`: a report holds braces of its own.
        return [p.replace("{first}", first).replace("{second}", second) for p in chain["prompts"]]

    def script(self, args: argparse.Namespace) -> list[Any]:
        """What the fake model does in each turn of the session."""
        if args.question:
            answers = json.loads((HERE / "fixture-answers.json").read_text(encoding="utf-8"))
            return [answers[args.question][args.answer]]
        script: list[Any] = next(c for c in self.listed if c["id"] == args.chain)["script"]
        return script

    def change(self, task: Task) -> Change:
        """The tests and the fix of a task, from its two commits."""
        remote, stores = f"https://github.com/{task['repository']}", STORES
        if self.made:
            remote, stores = f"file://{self.made}/remote", self.made
        store = stores / f"{task['repository'].replace('/', '__')}.git"
        if not store.exists():
            store.mkdir(parents=True)
            git(store, "init", "-q", "--bare")
        ends = task["base_commit"], task["fix_commit"]
        if not all(has(store, commit) for commit in ends):
            git(store, "fetch", "-q", "--depth", "1", remote, *ends)
        paths = git(store, "diff-tree", "-r", "-z", "--name-only", *ends).split("\0")[:-1]
        tests = [path for path in paths if TEST_PATH.search(path)]

        def patch(of: Iterable[str]) -> str:
            return git(store, "diff-tree", "-p", "--binary", *ends, "--", *of)

        code = [path for path in paths if path not in tests and not NEWS.match(path)]
        return Change(tests, patch(tests), patch(code))

    def qualified(self, chain: Chain, tests: dict[str, list[str]]) -> None:
        """Keep the tests that decide `chain` in its record."""
        listed = self._read(self.file)
        next(c for c in listed if c["id"] == chain["id"])["fail_to_pass"] = tests
        self.file.write_text(json.dumps(listed, indent=2) + "\n", encoding="utf-8")


@contextlib.contextmanager
def chains_of(args: argparse.Namespace) -> Iterator[Chains]:
    with tempfile.TemporaryDirectory(prefix="session-steps-") as directory:
        yield Chains(Path(directory) if args.fake else None)


def as_task(chain: Chain | Record) -> Task:
    """The chain as a task of the long-task bench, for its container, its index and its settings."""
    return {
        "id": chain["id"],
        "repository": chain["repository"],
        "base_commit": chain["base_commit"],
    }


# --- Where a session runs ---------------------------------------------------------------


class Box(NamedTuple):
    """Where a chain's checkout is: in a container of the long-task bench's image, or for the
    made-up chain in the directory `work` of this machine, with a home of its own."""

    checkout: str
    container: str = ""
    work: Path = Path()

    def start(
        self, *command: str, env: Mapping[str, str] | None = None, **pipes: Any
    ) -> subprocess.Popen[Any]:
        """`command` in the checkout, with `env` added to its environment."""
        added = dict(env or {})
        if self.container:
            # `--env NAME` takes the value from this call's environment: none is an argument.
            names = [word for name in added for word in ("--env", name)]
            where = ("--workdir", self.checkout, self.container)
            command = ("docker", "exec", "--interactive", *names, *where, *command)
            own, directory = dict(os.environ), None
        else:
            own, directory = self._own(), self.checkout
        return subprocess.Popen(command, env=own | added, cwd=directory, **pipes)

    def _own(self) -> dict[str, str]:
        """The environment of a directory of this machine: nothing of this shell's but PATH."""
        return {
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.work / "home"),
            "TMPDIR": str(self.work / "tmp"),
            "LANG": "C.UTF-8",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def sh(self, script: str, stdin: str = "") -> str:
        """What `script` prints; one that fails ends the run."""
        pipe = subprocess.PIPE
        ran = self.start("sh", "-ec", script, stdin=pipe, stdout=pipe, stderr=pipe)
        said: tuple[bytes, bytes] = ran.communicate(stdin.encode(*RAW))
        printed, errors = (text.decode(*RAW) for text in said)
        if ran.returncode:
            sys.exit(f"`{script[:80]}` failed\n{printed[-2000:]}{errors[-2000:]}")
        return printed

    def put(self, plugin: Path) -> str:
        """The directory of `plugin` as the client reads it."""
        if not self.container:
            return str(plugin.resolve())
        copied = long_task.docker("cp", str(plugin), f"{self.container}:/work/plugin")
        if copied.returncode:
            sys.exit(f"{self.container}: the plugin was not copied\n{copied.stderr}")
        return "/work/plugin"

    def apply(self, patch: str, *options: str) -> None:
        self.sh(shlex.join(["git", "apply", *options, "-"]), patch)

    def tests(self, repository: str, paths: Iterable[str]) -> str:
        """What pytest prints of the changed test files `paths`, and of the changed test data
        by the file that runs it."""
        files = [path for path in paths if TEST_FILE.search(path)]
        data = sorted({Path(path).stem for path in paths} - {Path(path).stem for path in files})
        runs = [files] if files else []
        if data and repository in DATA_RUNNER:
            runs.append([DATA_RUNNER[repository], "-k", " or ".join(data)])
        # A file that cannot be imported stops the run of the others without the option.
        options = "-q -rpfE --color=no --continue-on-collection-errors"
        pytest = f"timeout -s KILL {TESTS_CAP_S} python -m pytest {options}"
        return self.sh("\n".join(f"{pytest} {shlex.join(run)} 2>&1 || true" for run in runs))


def made_up_origin(chain: Chain | Record) -> str:
    return f"https://example.invalid/{chain['repository']}.git"


def lay_out(sandbox: Box, record: Record) -> None:
    """Write the files of a record into its empty checkout, as one commit with the tag that the
    record names as its base."""
    for path, text in record["files"].items():
        sandbox.sh(f"mkdir -p {Path(path).parent} && cat > {path}", text)
    who = "-c user.name=bench -c user.email=bench@loom.local -c commit.gpgsign=false"
    sandbox.sh(
        f"git init -q -b main && git remote add origin {made_up_origin(record)} && git add -A"
        f" && git {who} commit -qm start && git tag {record['base_commit']}"
    )


@contextlib.contextmanager
def box(chains: Chains, chain: Chain | Record, name: str, network: str = "") -> Iterator[Box]:
    """The checkout of `chain` at its base commit, with a chain's repository installed; gone at
    the end."""
    if chains.made:
        with tempfile.TemporaryDirectory(prefix=name, ignore_cleanup_errors=True) as directory:
            work = Path(directory)
            for part in ("home", "tmp"):
                (work / part).mkdir()
            sandbox = Box(str(work / "testbed"), work=work)
            if "kind" in chain:
                (work / "testbed").mkdir()
                lay_out(sandbox, chain)
            else:
                remote = f"file://{chains.made}/remote"
                git(work, "clone", "-q", "--single-branch", "--branch", "main", remote, "testbed")
                git(work / "testbed", "remote", "set-url", "origin", made_up_origin(chain))
            yield sandbox
        return
    if not long_task.docker("inspect", name).returncode:
        sys.exit(f"a container named {name} exists: it is running")
    try:
        sandbox = Box("/work/testbed", container=name)
        if "kind" in chain:
            long_task.container(name, network)
            long_task.sh(name, "mkdir testbed")
            lay_out(sandbox, chain)
            long_task.close_code_hosts(name)
        else:
            long_task.prepare(name, as_task(chain), network)
        yield sandbox
    finally:
        long_task.docker("rm", "--force", "--volumes", name)


# --- Which tests decide, and whether a patch passes them --------------------------------


def outcomes(printed: str) -> dict[str, str]:
    """What pytest's summary says of each test."""
    return {test: outcome for outcome, test in OUTCOME.findall(printed)}


def deciding(
    before: Mapping[str, str], alone: Mapping[str, Mapping[str, str]], together: Mapping[str, str]
) -> dict[str, list[str]]:
    """By task, the hidden tests that fail at the base and pass with the task's own fix. `alone`
    has the outcomes with each task's fix, `together` with both. A test that `before`, the run at
    the base, does not name was skipped there or cut by the time limit: it did not fail. A task
    with no test that did is refused, since nothing tells its fix from none, and so is one whose
    tests import a name that the fix adds, which no bug report tells, and fixes that break one
    another."""
    found = {}
    for task, after in alone.items():
        passed = [test for test, outcome in after.items() if outcome == "PASSED"]
        if any(before.get(test.split("::")[0]) == "ERROR" for test in passed):
            sys.exit(f"{task}: a file of its hidden tests cannot be imported without the fix")
        tests = [test for test in passed if before.get(test) in ("FAILED", "ERROR")]
        if not tests:
            sys.exit(f"{task}: no hidden test fails at the base and passes with the fix")
        lost = [test for test in tests if together.get(test) != "PASSED"]
        if lost:
            sys.exit(f"{task}: with both fixes {len(lost)} tests fail, {lost[0]} first")
        found[task] = sorted(tests)
    return found


def qualify(args: argparse.Namespace) -> int:
    """Whether the hidden tests decide the chain, and whether its planned failure prints its
    signature. No agent runs."""
    with chains_of(args) as chains:
        chain = chains.chain(args.chain)
        changes = {task["id"]: chains.change(task) for task in chains.pair(chain)}
        repository = chain["repository"]
        hidden = [path for change in changes.values() for path in change.tests]
        with box(chains, chain, f"session-steps-qualify-{chain['id']}") as sandbox:
            for change in changes.values():
                sandbox.apply(change.tests_patch)
            before = outcomes(sandbox.tests(repository, hidden))
            alone = {}
            for task, change in changes.items():
                sandbox.apply(change.fix_patch)
                alone[task] = outcomes(sandbox.tests(repository, change.tests))
                sandbox.apply(change.fix_patch, "--reverse")
            for change in changes.values():
                sandbox.apply(change.fix_patch)
            found = deciding(before, alone, outcomes(sandbox.tests(repository, hidden)))
            sandbox.sh(chain["break_"])
            if chain["signature"] not in sandbox.tests(repository, hidden):
                sys.exit(f"{chain['id']}: the planned failure does not print its signature")
        chains.qualified(chain, found)
    print(json.dumps({task: len(tests) for task, tests in found.items()}))
    return 0


def resolved(chains: Chains, chain: Chain, patch: str, name: str) -> bool:
    """Whether the checkout with `patch` passes the tests that decide both tasks."""
    changes = [chains.change(task) for task in chains.pair(chain)]
    hidden = [path for change in changes for path in change.tests]
    with box(chains, chain, name) as sandbox:
        if patch:
            # The agent's own version of a hidden test file gives way to the hidden one.
            sandbox.apply(patch, *(f"--exclude={path}" for path in hidden))
        for change in changes:
            sandbox.apply(change.tests_patch)
        after = outcomes(sandbox.tests(chain["repository"], hidden))
    return all(after.get(t) == "PASSED" for tests in chain["fail_to_pass"].values() for t in tests)


def grade(args: argparse.Namespace) -> int:
    """Write `resolved` for every valid session that has none yet: whether its patch passes the
    hidden tests, or it passes its question. Exits 1 when one could not be graded, after the
    others."""
    out, status = Path(args.out), 0
    with chains_of(args) as chains:
        for row in kept(out):
            if row["state"] != "valid" or row["resolved"]:
                continue
            cell = cell_of(out, row)
            patch, name = (cell / "patch.diff").read_bytes().decode(*RAW), name_of(out, cell)
            try:
                if question := row["question"]:
                    expect = chains.record(row["chain"])["questions"][question]["expect"]
                    good = read.answered_well(expect, stream_of(cell), patch)
                else:
                    chain = chains.chain(row["chain"])
                    good = resolved(chains, chain, patch, f"session-steps-grade-{name}")
                passed = "yes" if good else "no"
            except SystemExit as e:  # the next row's patch can still apply
                print(f"{name}: not graded: {e}", file=sys.stderr)
                status = 1
                continue
            rows = kept(out)  # again: a session can have added its row meanwhile
            next(r for r in rows if cell_of(out, r) == cell)["resolved"] = passed
            keep(out, rows)
            print(f"{name}: resolved {passed}", file=sys.stderr)
    return status


# --- The rows ---------------------------------------------------------------------------


def cell_of(out: Path, row: Mapping[str, Any]) -> Path:
    return out / str(row["chain"]) / row["question"] / f"{row['arm']}-{row['repetition']}"


def name_of(out: Path, cell: Path) -> str:
    return "-".join(cell.relative_to(out).parts)


def stream_of(cell: Path) -> list[dict[str, Any]]:
    with (cell / "stream.jsonl").open(encoding="utf-8") as stream:
        return read.rows_of(stream)


def kept(out: Path) -> list[dict[str, str]]:
    """The rows of every session under `out`."""
    file = out / "sessions.tsv"
    if not file.exists():
        return []
    with file.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def keep(out: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    written = out / "sessions.tsv.new"
    with written.open("w", encoding="utf-8", newline="") as f:
        table = csv.DictWriter(f, read.COLUMNS, delimiter="\t", lineterminator="\n")
        table.writeheader()
        table.writerows(rows)
    written.replace(out / "sessions.tsv")


def allowance(
    rows: Sequence[Mapping[str, str]], arm: str, cap: float, *, is_question: bool = False
) -> float:
    """What the next session of `arm` may spend, a chain's or (`is_question`) one with a question:
    what the sessions so far, invalid ones too, left of `cap`. A turn that was cut has no bill, so
    a session that ended inside a turn counts as at least what one of its arm and its kind is
    expected to cost. Refused when that of the next one is more than what is left."""
    bills = []
    for row in rows:
        ended = int(row["turns"]) >= (1 if row["question"] else TURNS)
        bills.append(((row["arm"], bool(row["question"])), float(row["dollars"]), ended))

    def expected(kind: tuple[str, bool]) -> float:
        """The mean of the sessions of this kind so far that ended their last turn."""
        whole = [dollars for of, dollars, ended in bills if of == kind and ended and dollars]
        return statistics.fmean(whole or [FIRST_QUESTION_USD if kind[1] else FIRST_SESSION_USD])

    left = cap - sum(d if ended else max(d, expected(of)) for of, d, ended in bills)
    costs = expected((arm, is_question))
    if costs > left:
        sys.exit(f"${left:.2f} of ${cap:.2f} is left and a session of {arm} costs ${costs:.2f}")
    return left


# --- One session ------------------------------------------------------------------------


def version(plugin: Path) -> str:
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    return str(manifest["version"])


def irrelevant_copy(copy: Path) -> Path:
    """This checkout's plugin with the output of every hook that can print a memory piped through
    `irrelevant_hook.mjs`."""
    shutil.copytree(PLUGIN, copy, ignore=shutil.ignore_patterns("tests"))
    for name in ("irrelevant_hook.mjs", "irrelevant.txt"):
        shutil.copy(HERE / name, copy)
    wiring = copy / "hooks/hooks.json"
    wired = json.loads(wiring.read_text(encoding="utf-8"))
    for matchers in wired["hooks"].values():
        for hook in (hook for matcher in matchers for hook in matcher["hooks"]):
            if RECALL_HOOK.search(hook["args"][0]):
                hook.update(command="bash", args=[*IRRELEVANT, *hook["args"]])
    wiring.write_text(json.dumps(wired), encoding="utf-8")
    return copy


def plugin_of(args: argparse.Namespace, scratch: Path) -> Path | None:
    if args.arm == "none":
        return None
    if args.arm == "irrelevant":
        return irrelevant_copy(scratch / "plugin")
    if args.arm == "program":
        return PLUGIN
    if not args.baseline_plugin:
        sys.exit("the arm today needs --baseline-plugin, the directory of a released plugin")
    baseline = Path(args.baseline_plugin)
    if version(baseline) == version(PLUGIN):
        sys.exit(f"--baseline-plugin is this checkout's version, {version(PLUGIN)}")
    return baseline


class Loom(NamedTuple):
    """The namespace of one session, as its client and its row need it."""

    env: dict[str, str]  # what the client needs in its environment to use it
    answered: Callable[[], bool]  # whether the server answered its first `context.pack`
    marks: bool = False  # whether the server marks notes that name a replaced decision


@contextlib.contextmanager
def seeded(args: argparse.Namespace, chain: Chain | Record) -> Iterator[Loom]:
    """A namespace that holds the chain's memories, erased at the end. The arm `none` has none."""
    if args.arm == "none":
        yield Loom({}, lambda: True)
        return
    task = as_task(chain)
    org, namespace = long_task.org(task), f"steps-{uuid.uuid4().hex[:12]}"
    scope = {"org": org, "namespace": namespace}
    loom = [sys.executable, "-m", "server.cli"]
    if not args.fake:
        loom = ["docker", "exec", args.server, "loom"]

    def mint(*claims: str) -> str:
        who = ("--subject", "session-steps", "--org", org, "--ttl-days", "1")
        done = subprocess.run(
            [*loom, "mint-token", *who, *claims], text=True, capture_output=True, check=False
        )
        if done.returncode:
            sys.exit(f"no token for {namespace}\n{done.stderr[-1000:]}")
        return done.stdout.strip().splitlines()[-1]

    admin = mint("--namespaces", namespace, "--roles", "admin")
    # The agent reads its own namespace and the chain's code, and no other session's.
    code = long_task.code_namespace(task)
    agent = mint("--namespaces", namespace, code, "--saves-to", namespace)
    with httpx.Client(base_url=args.server_url) as client:

        def post(op: str, body: dict[str, Any]) -> Any:
            # An erasure walks every table that can hold memory content.
            path = f"/v1/{op.removeprefix('/v1/')}"
            return post_json(client, path, body, token=admin, timeout_s=300, attempts=3)

        def packs() -> list[list[Any]]:
            rows: list[list[Any]] = post("insights.query", scope | {"sql": ANSWERED})["rows"]
            return rows

        def answered() -> bool:
            for _ in range(LEDGER_WAIT_S):
                with contextlib.suppress(httpx.HTTPError):
                    if found := packs():
                        return bool(found[0][0])
                time.sleep(1)
            return False

        with erase_on_exit_sync(post, org=org, scope="namespace"):
            remember_bench_namespace(org, namespace)
            if not register_bench_namespace_sync(
                post, org=org, namespace=namespace, description="one session of a chain"
            ):
                sys.exit(f"{namespace} is not registered at {args.server_url}")
            # The admin's token is a bot's that has read nothing, and such a write declares
            # where its content comes from: `labels: []`, from outside Loom.
            writer = {"agent": "team", "labels": []}
            for memory in chain["memories"]:
                waits = {"wait_for_verdict": True}  # for the status read below and the search
                stored = post("memory.set", scope | writer | memory | waits)
                if stored["status"] != "active":
                    sys.exit(f"{memory['memory_key']} was stored as {stored['status']}")
            packs()  # a server that cannot answer this fails here, before the session spends
            marks = bool(args.question) and wait_listed(post, scope)
            url = args.server_url if args.fake else args.loom_url
            yield Loom({"LOOM_BASE_URL": url, "LOOM_API_KEY": agent}, answered, marks)


@contextlib.contextmanager
def model(args: argparse.Namespace, chains: Chains, sandbox: Box) -> Iterator[dict[str, str]]:
    """What the client needs in its environment to reach its model."""
    if not chains.made:
        yield {"ANTHROPIC_API_KEY": Path(args.api_key_file).read_text(encoding="utf-8").strip()}
        return
    script = chains.made / "script.json"
    script.write_text(json.dumps(chains.script(args)), encoding="utf-8")
    command = ["node", str(HERE / "fake_model.mjs"), str(script), sandbox.checkout]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as fake:
        assert fake.stdout
        try:
            url = fake.stdout.readline().strip()
            yield {"ANTHROPIC_API_KEY": "fake", "ANTHROPIC_BASE_URL": url}
        finally:
            fake.terminate()


def converse(
    client: subprocess.Popen[str],
    prompts: Sequence[str],
    stream: TextIO,
    before: Callable[[int], None],
) -> None:
    """Give the client its prompts, each once the turn before it has its `result`, and copy its
    stream. `before(turn)` runs before each prompt goes out."""
    stdin, stdout = client.stdin, client.stdout
    assert stdin and stdout
    turns = iter(enumerate(prompts, 1))

    def ask() -> None:
        turn, prompt = next(turns, (0, ""))
        # A client that has ended (its budget is spent) takes no prompt: its stream says so.
        with contextlib.suppress(BrokenPipeError):
            if not turn:
                stdin.close()
                return
            before(turn)
            message = {"role": "user", "content": prompt}
            stdin.write(json.dumps({"type": "user", "message": message}) + "\n")
            stdin.flush()

    ask()
    for line in stdout:
        stream.write(line)
        if read.results(read.rows_of([line])):
            ask()
    # The prompt that an ended client did not take is still in the buffer. The close sends it once
    # more, which would raise in `Popen.__exit__`.
    with contextlib.suppress(BrokenPipeError):
        stdin.close()
    client.wait()


@contextlib.contextmanager
def ctrl_c(how: int) -> Iterator[None]:
    """Inside, a Ctrl-C waits for the end of the block (`SIG_BLOCK`) or is raised at once
    (`SIG_UNBLOCK`). Where it waits, it does not end a command started there either."""
    outside = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(how, {signal.SIGINT})  # raises one that waited
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, outside)


def play(
    sandbox: Box,
    chain: Chain | Record,
    prompts: Sequence[str],
    command: Sequence[str],
    env: Mapping[str, str],
    cell: Path,
) -> tuple[float, KeyboardInterrupt | SystemExit | None]:
    """Run the client on `prompts` and keep its stream and its patch in `cell`: its seconds, and
    what made the runner end it, None when it did not."""

    def before(turn: int) -> None:
        if turn == BREAK_TURN and "kind" not in chain:
            sandbox.sh(chain["break_"])

    patch, stopped = "", None
    started = time.monotonic()
    with (
        (cell / "stream.jsonl").open("w", encoding="utf-8") as stream,
        (cell / "client.log").open("w") as log,
        sandbox.start(
            *command,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            encoding="utf-8",
            errors="replace",
        ) as client,
    ):
        try:
            with ctrl_c(signal.SIG_UNBLOCK):
                converse(client, prompts, stream, before)
                # Against the base commit, so a fix the agent committed is in the patch too. `grade`
                # leaves the hidden test files out by name, and a rename goes by its new name alone.
                diff = f"git diff --cached --binary --no-renames {chain['base_commit']}"
                patch = sandbox.sh(f"git add -A && {diff}")
        except (KeyboardInterrupt, SystemExit) as e:  # what it spent still has to be in a row
            client.terminate()  # or its `docker exec`: the client then ends with the container
            stopped = e
    (cell / "patch.diff").write_bytes(patch.encode(*RAW))
    return time.monotonic() - started, stopped


def network_of(args: argparse.Namespace) -> str:
    """The Docker network of the Loom server's container."""
    mode = ("inspect", "--format", "{{.HostConfig.NetworkMode}}", args.server)
    network = long_task.docker(*mode).stdout.strip()
    return network or sys.exit(f"no container {args.server}: start the Loom stack or name --server")


def session(args: argparse.Namespace) -> int:
    """One session and its row, which whatever ended it holds the dollars the client last stated:
    a turn that was cut has none. Exits 2 when the session is not valid. Ctrl-C is raised again once
    the row is kept, so that it also ends a loop over sessions."""
    out = Path(args.out)
    names = ("chain", "question", "arm", "repetition")
    row: dict[str, Any] = {name: getattr(args, name) for name in names}
    cell = cell_of(out, row)
    if cell.exists():
        sys.exit(f"{cell} exists: a session is never run over")
    if not args.fake and not (args.max_usd and args.api_key_file):
        sys.exit("a session spends model money: name --max-usd and --api-key-file")
    is_question, left = bool(args.question), 0.0
    if args.max_usd:
        left = allowance(kept(out), args.arm, args.max_usd, is_question=is_question)
    with chains_of(args) as chains, tempfile.TemporaryDirectory() as scratch:
        chain: Chain | Record
        if is_question:
            chain = chains.record(args.chain)
            prompts, signature = [chain["questions"][args.question]["prompt"]], ""
        else:
            chain = chains.chain(args.chain)
            if not chain["fail_to_pass"]:
                sys.exit(f"{args.chain} is not qualified: no test decides it")
            prompts, signature = chains.prompts(chain), chain["signature"]
        plugin = plugin_of(args, Path(scratch))
        network = network_of(args) if plugin and not args.fake else ""
        with seeded(args, chain) as loom:
            name = f"session-steps-{name_of(out, cell)}"
            with (
                box(chains, chain, name, network) as sandbox,
                model(args, chains, sandbox) as model_env,
            ):
                command = [
                    # Killed where it runs, so no agent edits on while the patch is read.
                    *("timeout", "--signal", "KILL", str(long_task.WALL_CAP_S)),
                    *(args.claude, "--print", "--verbose", "--include-hook-events"),
                    *("--input-format", "stream-json", "--output-format", "stream-json"),
                    *("--model", long_task.MODEL, "--dangerously-skip-permissions"),
                    *("--disallowedTools", "WebSearch,WebFetch"),
                    *(("--plugin-dir", sandbox.put(plugin)) if plugin else ()),
                    *(("--max-budget-usd", f"{left:.2f}") if left else ()),
                ]
                env = CLIENT | model_env | loom.env | OPTIONS.get(args.arm, {})
                # Nothing before this leaves a folder, so a failed start reruns. From here on a
                # Ctrl-C waits for the row: a folder without one hides what the session cost.
                with ctrl_c(signal.SIG_BLOCK):
                    cell.mkdir(parents=True)
                    # The code host gives a bug report as it is at this moment.
                    (cell / "prompts.json").write_text(json.dumps(prompts, indent=2), "utf-8")
                    seconds, stopped = play(sandbox, chain, prompts, command, env, cell)
                    said = stream_of(cell)
                    why = ""
                    if stopped:
                        first = (str(stopped) or "Ctrl-C").splitlines()[0]
                        why = f"the runner stopped it: {first}"
                    row |= read.session_row(
                        said,
                        arm=args.arm,
                        version=version(plugin) if plugin else "",
                        turns=len(prompts),
                        memories=chain["memories"],
                        signature=signature,
                        # A session the runner stopped is invalid whatever the ledger says.
                        answered=bool(stopped) or loom.answered(),
                        capped=seconds >= long_task.WALL_CAP_S,
                        stopped=why,
                    )
                    row |= {"repository": chain["repository"], "wall_seconds": f"{seconds:.1f}"}
                    if is_question and plugin:
                        told = "yes" if read.mark_shown(said) else "no"
                        row["mark_shown"] = told if loom.marks else "not run"
                    # Before the erasure, whose failure must not lose the bill.
                    keep(out, [*kept(out), row])
    print(json.dumps(row))
    if isinstance(stopped, KeyboardInterrupt):
        raise stopped
    return 2 if row["state"] == "invalid" else 0


def compare(args: argparse.Namespace) -> int:
    """The comparison of the arms: a table on stderr, JSON on stdout. Exits 2 without a pair of
    chain sessions and without a session on the replaced decision."""
    found = read.report(kept(Path(args.out)))
    print(read.table(found), file=sys.stderr)
    print(json.dumps(found))
    if not found["program_against"] and not found["replaced_decision"]:
        print("not valid: no repetition has both `program` and another arm graded", file=sys.stderr)
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    actions = parser.add_subparsers(dest="action", required=True)

    def action(name: str, does: Callable[[argparse.Namespace], int], text: str) -> Any:
        added = actions.add_parser(name, help=text)
        added.set_defaults(does=does)
        return added

    def settings(_: argparse.Namespace) -> int:
        print(long_task.settings([as_task(chain) for chain in Chains().listed]))
        return 0

    def index(args: argparse.Namespace) -> int:
        long_task.index(as_task(Chains().chain(args.chain)), args)
        return 0

    checked = action("qualify", qualify, "check that the hidden tests decide a chain")
    one = action("session", session, "run one session and add its row: spends model money")
    judges = "judge each session: the hidden tests on its patch, or the patterns of its question"
    graded = action("grade", grade, judges)
    compared = action("report", compare, "compare the arms")
    action("settings", settings, "print the lines a Loom stack's .env needs for the chains")
    indexed = action("index", index, "index a chain's repository at its base commit")
    for each in (checked, one, indexed):
        each.add_argument("--chain", required=True)
    for each in (one, graded, compared):
        each.add_argument("--out", required=True, help="the folder of the sessions")
    for each in (checked, one, graded):
        each.add_argument("--fake", action="store_true", help="the made-up chain, on this machine")
    for each in (one, indexed):
        each.add_argument("--server", default="loom-server", help="the Loom server's container")
    one.add_argument("--arm", choices=read.ARMS, required=True)
    one.add_argument("--question", choices=read.QUESTIONS, default="", help="of session-store")
    one.add_argument("--answer", choices=("pass", "fail"), default="pass", help="with --fake")
    one.add_argument("--repetition", type=int, default=1)
    one.add_argument("--baseline-plugin", default="", help="the plugin of the arm today")
    cap = "the cap on all rows of --out, with an estimate for a turn that was cut"
    one.add_argument("--max-usd", type=float, default=0.0, help=cap)
    one.add_argument("--api-key-file", default="")
    one.add_argument("--claude", default="claude", help="the client, where it runs")
    one.add_argument("--loom-url", default="http://loom:7777", help="as the container reaches it")
    one.add_argument("--server-url", default="http://127.0.0.1:7777", help="as this runner does")
    args = parser.parse_args()
    does: Callable[[argparse.Namespace], int] = args.does
    return does(args)


if __name__ == "__main__":
    sys.exit(main())
