"""The pull request gate on pinned contracts: a change to the schema of an op or route
that carries a contract names it in the changelog entry, and a contract rise takes the
Backward Incompatible Change category, says `contract N` and has its deprecation rows in
the newest release.

It compares `tests/unit/snapshots/stable_op_contracts.json` at the head of the pull
request and at its merge base with the base branch (`server.operations.stable_contracts`),
so a change the base branch made since the fork is not read as the pull request's. It
reads the changelog from the body as the release tooling does
(`scripts/release/prepare.py`), and `server/operations/deprecations.py` at the newest
released final tag below the merge base with `ast`, so it runs on a checkout with no
dependencies installed.

With `--check-base-requests` it also validates each request of
`sdk/testdata/stable_op_vectors.json` at the merge base, one per field of each pinned op,
beside the identity the file names, with the input models of the build checked out, which
must be the head (the workflow checks out the head, not the merge commit): while an op
keeps its contract, a request an SDK a release behind sends is still taken. That check
imports the build, so it needs the project installed.

    PR_BODY="$(gh pr view --json body -q .body)" \\
        python scripts/gates/stable_contract_changelog.py --base origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.release.prepare import (  # noqa: E402
    NO_ENTRY,
    UNCLASSIFIED,
    changelog,
    released_final,
)
from server.operations.deprecations import Deprecation  # noqa: E402
from server.operations.stable_contracts import (  # noqa: E402
    DEPRECATIONS_FILE,
    ContractChange,
    bumped,
    check_bumps,
    diff_contract,
    entry_name,
    row_field,
    row_side,
)

SNAPSHOT = "tests/unit/snapshots/stable_op_contracts.json"
VECTORS = "sdk/testdata/stable_op_vectors.json"
BREAKING = "Backward Incompatible Change"


class Git(Protocol):
    def show(self, rev: str, path: str) -> str | None:
        """The file at `path` in `rev`; None when `rev` has no such file."""
        ...

    def newest_tag(self, rev: str) -> str | None:
        """The newest released final tag merged into `rev` (`newest_final`); None when
        there is none."""
        ...

    def merge_base(self, base: str, head: str) -> str:
        """The commit `head` forked from `base` at."""
        ...


class _Checkout:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=False
        )

    def show(self, rev: str, path: str) -> str | None:
        out = self._git("show", f"{rev}:{path}")
        return out.stdout if out.returncode == 0 else None

    def newest_tag(self, rev: str) -> str | None:
        out = self._git("tag", "--merged", rev, "--sort=-v:refname", "--list", "v*")
        if out.returncode != 0:
            raise SystemExit(f"git tag --merged {rev}: {out.stderr.strip()}")
        return newest_final(out.stdout.split())

    def merge_base(self, base: str, head: str) -> str:
        out = self._git("merge-base", base, head)
        if out.returncode != 0:
            raise SystemExit(f"git merge-base {base} {head}: {out.stderr.strip()}")
        return out.stdout.strip()


def newest_final(tags: Iterable[str]) -> str | None:
    """The first released final tag of `tags`, listed newest first (`released_final`): a
    release candidate's (`v1.3.0-rc.1`) is no release, and neither is a final tag whose
    tag run published nothing."""
    return next(filter(released_final, tags), None)


def read_rows(source: str) -> list[Deprecation]:
    """The rows of a `deprecations.py` text, read with `ast`: each row is a call with
    literal arguments, so no build is imported. A text with no `DEPRECATIONS` tuple of such
    calls, or a row whose arguments are not a `Deprecation`'s, raises ValueError."""
    for node in ast.parse(source).body:
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if not (isinstance(target, ast.Name) and target.id == "DEPRECATIONS"):
            continue
        value = node.value
        if not isinstance(value, ast.Tuple | ast.List):
            raise ValueError("DEPRECATIONS is not a tuple of rows")
        rows = []
        for call in value.elts:
            if not isinstance(call, ast.Call):
                raise ValueError("a DEPRECATIONS row is not a call")
            args = [ast.literal_eval(a) for a in call.args]
            kwargs = {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg}
            try:
                rows.append(Deprecation(*args, **kwargs))
            except TypeError as e:
                raise ValueError(f"{ast.unparse(call)} is not a Deprecation row: {e}") from e
        return rows
    raise ValueError("no DEPRECATIONS assignment")


def _snapshot(text: str | None) -> dict[str, Any]:
    return json.loads(text) if text is not None else {"ops": {}, "routes": {}}


def check(fork: str, head: str, body: str, git: Git) -> tuple[list[str], str]:
    """The gate's refusals, and what it found when there are none: `head` against `fork`,
    the commit it forked from the base branch at."""
    old, new = _snapshot(git.show(fork, SNAPSHOT)), _snapshot(git.show(head, SNAPSHOT))
    changes = diff_contract(old, new)
    rises = bumped(old, new)
    keys = sorted({c.key for c in changes} | rises.keys())
    if not keys:
        return [], "no stable contract change"
    errors: list[str] = []
    category, entry, _ = changelog(body)
    if category == UNCLASSIFIED or NO_ENTRY in category or not entry:
        errors.append(
            f"a stable contract change needs a changelog category with an entry (now: {category})"
        )
    errors += [
        f"the changelog entry names no `{entry_name(key)}`; a stable contract change names "
        "each op or route it changes"
        for key in keys
        if f"`{entry_name(key)}`" not in entry
    ]
    head_rows = git.show(head, DEPRECATIONS_FILE)
    try:
        rows = read_rows(head_rows) if head_rows is not None else []
    except (SyntaxError, ValueError) as e:
        errors.append(f"{DEPRECATIONS_FILE} at {head} cannot be read: {e}")
        rows = []
    if rises:
        announced = _announced(rises, changes, rows)
        errors += _released(fork, category, entry, rises, announced, git)
    errors += check_bumps(old, new, rows)
    return errors, "stable contract changes: " + ", ".join(entry_name(k) for k in keys)


def _announced(
    rises: Mapping[str, int], changes: Sequence[ContractChange], rows: Sequence[Deprecation]
) -> dict[str, set[tuple[str, str]]]:
    """For each rise, the fields a release must already announce, as (field, side): each
    one a breaking change touches, and each one a head row at the new contract names, so
    a meaning change with the same shape, which only its `changed` row shows, is held to
    the release too."""
    return {
        key: {
            (row_field(c), row_side(c.side))
            for c in changes
            if c.key == key and c.breaking and c.side
        }
        | {(r.field, r.side) for r in rows if r.op == entry_name(key) and r.contract == b}
        for key, b in rises.items()
    }


def _released(
    fork: str,
    category: str,
    entry: str,
    rises: Mapping[str, int],
    announced: Mapping[str, set[tuple[str, str]]],
    git: Git,
) -> list[str]:
    """Why each rise is not yet announced: its category and entry, and a row at the new
    contract for each of its `announced` fields in the newest release below `fork`. A row
    a release carries for an earlier rise announced that rise, not this one."""
    errors: list[str] = []
    for key, b in rises.items():
        if category != BREAKING or f"contract {b}" not in entry:
            errors.append(
                f"`{entry_name(key)}` contract {b}: a contract bump takes the {BREAKING} "
                f"category and says `contract {b}` in the entry"
            )
    tag = git.newest_tag(fork)
    if tag is None:
        return [
            *errors,
            "no release tag below the merge base; a bump needs a released deprecation row",
        ]
    text = git.show(tag, DEPRECATIONS_FILE)
    if text is None:
        return errors + [
            f"`{entry_name(key)}` contract {b}: {tag} carries no {DEPRECATIONS_FILE}; announce "
            "the change in a released deprecation row first"
            for key, b in rises.items()
        ]
    try:
        held = {(r.op, r.field, r.side, r.contract) for r in read_rows(text)}
    except (SyntaxError, ValueError) as e:
        return [*errors, f"{DEPRECATIONS_FILE} at {tag} cannot be read: {e}"]
    for key, b in rises.items():
        for field, side in sorted(announced[key]):
            if (entry_name(key), field, side, b) not in held:
                errors.append(
                    f"`{entry_name(key)}` contract {b}: {field} has no contract {b} deprecation "
                    f"row in {tag}; announce it a minor release ahead"
                )
    return errors


def base_request_errors(fork: str, head: str, git: Git) -> list[str]:
    """Each request of the stable-op vectors at `fork` that the input model of the build
    checked out refuses, sent beside its op's identity (the identity keys its input takes,
    as the generator validated it); none when `fork` has no vectors. Only an op `head` pins
    at the vectors' contract is held to them, since a raised contract or an op that left the
    stable set may refuse what the base sent. `check` holds a rise to its deprecation rows
    in the newest release, and an op that left the set only to a `removed` row in `head`'s
    deprecations."""
    text = git.show(fork, VECTORS)
    if text is None:
        return []
    from pydantic import ValidationError

    from server.operations.registry import ALL_OPERATIONS

    pinned = {
        name: entry["contract"]
        for name, entry in _snapshot(git.show(head, SNAPSHOT))["ops"].items()
    }
    ops = {op.name: op for op in ALL_OPERATIONS}
    vectors = json.loads(text)
    errors: list[str] = []
    for vector in vectors["ops"]:
        name = vector["op"]
        if pinned.get(name) != vector["contract"]:
            continue
        for request in vector["requests"]:
            refused = f"base request of {name} (field {request['field']}) is refused by this build"
            op = ops.get(name)
            if op is None:
                errors.append(f"{refused}: it serves no {name}")
                continue
            try:
                op.input_model.model_validate({**vector["identity"], **request["body"]})
            except ValidationError as e:
                why = "; ".join(
                    f"{'.'.join(str(part) for part in error['loc']) or 'body'}: {error['msg']}"
                    for error in e.errors()
                )
                errors.append(f"{refused}: {why}")
    return errors


def main(argv: Sequence[str] | None = None, body: str | None = None, git: Git | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the pull request's base commit")
    parser.add_argument("--head", required=True, help="the pull request's head commit")
    parser.add_argument(
        "--check-base-requests",
        action="store_true",
        help="also validate the base's stable-op vectors with the build checked out",
    )
    args = parser.parse_args(argv)
    git = git or _Checkout(ROOT)
    fork = git.merge_base(args.base, args.head)
    errors, found = check(
        fork, args.head, os.environ.get("PR_BODY", "") if body is None else body, git
    )
    if args.check_base_requests:
        errors += base_request_errors(fork, args.head, git)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(found)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
