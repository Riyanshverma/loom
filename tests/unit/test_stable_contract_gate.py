"""The pull request gate on pinned contracts (`scripts/gates/stable_contract_changelog.py`):
a schema change since the merge base names each op it changes in the changelog entry, and
a contract rise takes the Backward Incompatible Change category, says `contract N` and has
its deprecation rows in the newest final release, which the gate reads at the tag and fails
closed without. With `--check-base-requests`, this build takes each base request of an op
still at its contract. The rise of the stable ops that label what they store passes on the
rows the release before carries, and fails without them."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from scripts.gates.stable_contract_changelog import (
    SNAPSHOT,
    VECTORS,
    _Checkout,
    base_request_errors,
    main,
    newest_final,
    read_rows,
)
from scripts.release.prepare import UNRELEASED
from server.core.paths import REPO_ROOT
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.operations import registry
from server.operations.deprecations import Deprecation
from server.operations.stable_contracts import DEPRECATIONS_FILE, flatten

ROWS_FILE = """
from server.operations.deprecations import Deprecation

DEPRECATIONS: tuple[Deprecation, ...] = (
{rows}
)
"""
NOTE_ROW = 'Deprecation("x.read", "note", "output", "deprecated", 2, "Read `total` instead."),'
CHANGED_ROW = 'Deprecation("x.read", "note", "output", "changed", 2, "`note` names the unit."),'


class _Out(BaseModel):
    total: int
    note: str = ""


class _OutMore(_Out):
    count: int = 0


class _OutLessNote(BaseModel):
    total: int


class _In(BaseModel):
    q: str


def _snap(out: type[BaseModel] = _Out, contract: int = 1) -> str:
    entry = {
        "contract": contract,
        "maturity": "stable",
        "input": flatten(_In, side="input"),
        "output": flatten(out, side="output"),
    }
    return json.dumps({"version": 1, "ops": {"x.read": entry}, "routes": {}})


def _rows(*rows: str) -> str:
    return ROWS_FILE.format(rows="\n".join(f"    {r}" for r in rows))


class _Git:
    """The files of each revision; `head` forked from `base` at `fork`."""

    def __init__(
        self, files: dict[tuple[str, str], str], tag: str | None = "v1.2.0", fork: str = "base"
    ) -> None:
        self.files = files
        self.tag = tag
        self.fork = fork

    def show(self, rev: str, path: str) -> str | None:
        return self.files.get((rev, path))

    def newest_tag(self, rev: str) -> str | None:
        assert rev == self.fork
        return self.tag

    def merge_base(self, base: str, head: str) -> str:
        assert (base, head) == ("base", "head")
        return self.fork


def _body(category: str, entry: str) -> str:
    return (
        "### Changelog category (leave one):\n\n"
        f"- {category}\n\n"
        "### Changelog entry (one or two sentences):\n\n"
        f"{entry}\n\n"
        "### Why\n\nBecause.\n"
    )


def _gate(capsys: pytest.CaptureFixture[str], git: _Git, body: str) -> tuple[int, list[str]]:
    code = main(["--base", "base", "--head", "head"], body, git)
    out = capsys.readouterr()
    return code, (out.err or out.out).splitlines()


def _files(
    old: str, new: str, *, head_rows: str = "", tag_rows: str | None = None
) -> dict[tuple[str, str], str]:
    files = {
        ("base", SNAPSHOT): old,
        ("head", SNAPSHOT): new,
        ("head", DEPRECATIONS_FILE): head_rows or _rows(),
    }
    if tag_rows is not None:
        files[("v1.2.0", DEPRECATIONS_FILE)] = tag_rows
    return files


BUMP = "`x.read` contract 2: `note` is gone from the answer; read `total`."


def test_no_snapshot_change_passes(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap()))
    assert _gate(capsys, git, "") == (0, ["no stable contract change"])
    # A pull request that adds the snapshot for the first time names its ops too.
    del git.files[("base", SNAPSHOT)]
    code, lines = _gate(capsys, git, _body("New Feature", "Pins `x.read`."))
    assert (code, lines) == (0, ["stable contract changes: x.read"])


def test_an_additive_change_names_the_op(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutMore)))
    assert _gate(capsys, git, _body("Improvement", "The answer counts what it read."))[1] == [
        "the changelog entry names no `x.read`; a stable contract change names each op or "
        "route it changes"
    ]
    assert _gate(capsys, git, _body("Improvement", "`x.read` answers `count`.")) == (
        0,
        ["stable contract changes: x.read"],
    )


def test_a_category_without_an_entry_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutMore)))
    code, lines = _gate(capsys, git, _body("Not for changelog", "`x.read` answers `count`."))
    assert code == 1
    assert lines[0] == (
        "a stable contract change needs a changelog category with an entry "
        "(now: Not for changelog (changelog entry is not required))"
    )


def test_a_bump_needs_the_breaking_category(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(
        _files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows(NOTE_ROW))
    )
    code, lines = _gate(capsys, git, _body("Improvement", BUMP))
    assert (code, lines) == (
        1,
        [
            "`x.read` contract 2: a contract bump takes the Backward Incompatible Change "
            "category and says `contract 2` in the entry"
        ],
    )


def test_a_bump_with_a_released_row_passes(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(
        _files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows(NOTE_ROW))
    )
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        0,
        ["stable contract changes: x.read"],
    )


# The gate run in its own interpreter, on the files and tag passed on stdin.
_ISOLATED_GATE = """
import json, sys
sys.path.insert(0, sys.argv[1])
from scripts.gates.stable_contract_changelog import main

files, tag, body = json.load(sys.stdin)


class Git:
    def show(self, rev, path):
        return files.get(f"{rev}:{path}")

    def newest_tag(self, rev):
        return tag

    def merge_base(self, base, head):
        return "base"


raise SystemExit(main(["--base", "base", "--head", "head"], body, Git()))
"""


def test_the_gate_runs_on_a_python_with_no_packages() -> None:
    """Fails when the gate, or a module it imports, needs a package the standard library
    does not hold: the workflow runs it on a bare Python with nothing installed, which
    `-S` (no site-packages) and `-I` (no environment, no user packages) stand for here."""
    files = _files(
        _snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows(NOTE_ROW)
    )
    sent = [{f"{rev}:{path}": text for (rev, path), text in files.items()}, "v1.2.0"]
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _ISOLATED_GATE, str(REPO_ROOT)],
        input=json.dumps([*sent, _body("Backward Incompatible Change", BUMP)]),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert (run.returncode, run.stdout, run.stderr) == (0, "stable contract changes: x.read\n", "")


def test_a_bump_whose_row_is_not_released_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows()))
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        [
            "`x.read` contract 2: note has no contract 2 deprecation row in v1.2.0; announce "
            "it a minor release ahead"
        ],
    )


def test_a_same_shape_bump_needs_its_changed_row_released(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a rise no schema change shows, which its `changed` row alone justifies,
    passes while no release carries that row."""
    entry = "`x.read` contract 2: `note` names the unit it counts in."
    git = _Git(_files(_snap(), _snap(contract=2), head_rows=_rows(CHANGED_ROW), tag_rows=_rows()))
    assert _gate(capsys, git, _body("Backward Incompatible Change", entry)) == (
        1,
        [
            "`x.read` contract 2: note has no contract 2 deprecation row in v1.2.0; announce "
            "it a minor release ahead"
        ],
    )
    git.files[("v1.2.0", DEPRECATIONS_FILE)] = _rows(CHANGED_ROW)
    assert _gate(capsys, git, _body("Backward Incompatible Change", entry)) == (
        0,
        ["stable contract changes: x.read"],
    )


def test_a_row_released_for_an_earlier_rise_announces_no_later_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the row a release carries for the field's rise to contract 2 reads as the
    announcement of its rise to 3, which no release named."""
    at_three = NOTE_ROW.replace(", 2,", ", 3,")
    files = _files(
        _snap(contract=2),
        _snap(_OutLessNote, 3),
        head_rows=_rows(NOTE_ROW, at_three),
        tag_rows=_rows(NOTE_ROW),
    )
    git = _Git(files)
    body = _body("Backward Incompatible Change", BUMP.replace("contract 2", "contract 3"))
    assert _gate(capsys, git, body) == (
        1,
        [
            "`x.read` contract 3: note has no contract 3 deprecation row in v1.2.0; announce "
            "it a minor release ahead"
        ],
    )
    git.files[("v1.2.0", DEPRECATIONS_FILE)] = _rows(NOTE_ROW, at_three)
    assert _gate(capsys, git, body) == (0, ["stable contract changes: x.read"])


def test_a_route_side_that_went_is_announced_by_its_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a route's event stream that went asks the release for a row naming `$`,
    which says nothing of the stream, instead of one naming the side."""

    def route(contract: int, *events: str) -> str:
        entry: dict[str, Any] = {"contract": contract, "maturity": "stable"}
        entry["response"] = flatten(_Out, side="output")
        entry |= {f"event:{name}": flatten(_Out, side="output") for name in events}
        return json.dumps({"version": 1, "ops": {}, "routes": {"/v1/x": entry}})

    row = 'Deprecation("/v1/x", "event:hit", "output", "removed", 2, "Read `response`."),'
    body = _body("Backward Incompatible Change", "`/v1/x` contract 2 sends no `hit` event.")
    files = _files(route(1, "hit"), route(2), head_rows=_rows(row), tag_rows=_rows(row))
    git = _Git(files)
    assert _gate(capsys, git, body) == (0, ["stable contract changes: /v1/x"])
    git.files[("v1.2.0", DEPRECATIONS_FILE)] = _rows()
    assert _gate(capsys, git, body) == (
        1,
        [
            "`/v1/x` contract 2: event:hit has no contract 2 deprecation row in v1.2.0; "
            "announce it a minor release ahead"
        ],
    )


def test_the_head_is_compared_from_its_merge_base(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a change the base branch made after the fork, here `count` added, reads as
    the pull request removing it."""
    files = _files(_snap(_OutMore), _snap())
    files[("fork", SNAPSHOT)] = _snap()
    assert _gate(capsys, _Git(files, fork="fork"), "") == (0, ["no stable contract change"])


def test_a_release_candidate_is_no_release() -> None:
    assert newest_final(["v1.5.0-rc.1", "v1.4.2", "v1.4.1"]) == "v1.4.2"
    assert newest_final(["v1.3.0-rc.2", "v1.3.0-rc.1"]) is None


def test_a_final_tag_that_published_nothing_is_no_release(tmp_path: Path) -> None:
    """Fails when a final tag whose tag run published nothing (`UNRELEASED`), merged
    above a released one, is read as the newest release: no user received its rows, so a
    rise checked against them would break callers no release warned."""
    dead = max(UNRELEASED)
    assert newest_final(["v9.0.0-rc.1", dead, "v0.1.0"]) == "v0.1.0"
    # The same through git, the newest first as `git tag --sort=-v:refname` lists them.
    git = ["git", "-C", str(tmp_path), "-c", "user.name=test", "-c", "user.email=a@example.com"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for tag in ("v0.1.0", dead):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", tag], check=True)
        subprocess.run([*git, "tag", tag], check=True)
    assert _Checkout(tmp_path).newest_tag("HEAD") == "v0.1.0"


def test_a_tag_without_the_rows_file_fails_closed(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW)))
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        [
            "`x.read` contract 2: v1.2.0 carries no server/operations/deprecations.py; announce "
            "the change in a released deprecation row first"
        ],
    )


def test_no_release_tag_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW)), tag=None)
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        ["no release tag below the merge base; a bump needs a released deprecation row"],
    )


def test_a_break_without_a_bump_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote)))
    code, lines = _gate(
        capsys, git, _body("Backward Incompatible Change", "`x.read` drops `note`.")
    )
    assert (code, lines) == (
        1,
        [
            "x.read: note removed is a breaking change; raise contract from 1 to 2 and add its "
            "row to server/operations/deprecations.py"
        ],
    )


def test_rows_are_read_without_importing_them() -> None:
    rows: list[Any] = read_rows(
        _rows(
            NOTE_ROW,
            'Deprecation(op="y.read", field="", side="input", '
            'status="removed", contract=1, instead="Call `x.read`.")',
        )
    )
    assert [(r.op, r.field, r.status, r.contract) for r in rows] == [
        ("x.read", "note", "deprecated", 2),
        ("y.read", "", "removed", 1),
    ]
    with pytest.raises(ValueError, match="no DEPRECATIONS"):
        read_rows("ROWS = ()\n")
    # A row of another field set, as an older or newer build may write, names the row.
    with pytest.raises(ValueError, match=r"Deprecation\('x.read', since=2\) is not a"):
        read_rows(_rows("Deprecation('x.read', since=2),"))
    # So does one with more arguments than a row holds, which is refused, not cut short.
    with pytest.raises(ValueError, match=r"'Read `total` instead.', 'extra'\) is not a"):
        read_rows(_rows(NOTE_ROW.replace("),", ', "extra"),')))


def _vectors(*requests: tuple[str, str, dict[str, Any]], contract: int = 1) -> str:
    """Vectors as the generator writes them: the client's identity, and each op the
    identity keys its input takes (here `org` and `namespace`)."""
    ops: dict[str, list[dict[str, Any]]] = {}
    for op, field, body in requests:
        ops.setdefault(op, []).append({"field": field, "body": body})
    scope = {"org": "acme", "namespace": "team"}
    vectors = [
        {"op": op, "contract": contract, "identity": scope, "requests": rs}
        for op, rs in ops.items()
    ]
    return json.dumps({"identity": {**scope, "agent": "vectors"}, "ops": vectors})


def _pinned(contracts: dict[str, int]) -> str:
    """A snapshot that pins each op at its contract."""
    ops = {op: {"contract": c, "maturity": "stable"} for op, c in contracts.items()}
    return json.dumps({"version": 1, "ops": ops, "routes": {}})


def _base_requests(
    capsys: pytest.CaptureFixture[str], vectors: str | None, snapshot: str
) -> tuple[int, list[str]]:
    git = _Git(_files(snapshot, snapshot))
    if vectors is not None:
        git.files[("base", VECTORS)] = vectors
    code = main(["--base", "base", "--head", "head", "--check-base-requests"], "", git)
    out = capsys.readouterr()
    return code, (out.err or out.out).splitlines()


def test_the_base_requests_this_build_takes_pass(capsys: pytest.CaptureFixture[str]) -> None:
    committed = (REPO_ROOT / VECTORS).read_text(encoding="utf-8")
    snapshot = (REPO_ROOT / SNAPSHOT).read_text(encoding="utf-8")
    # Every op of the vectors is pinned at its contract, so every request is checked.
    pinned = {op: entry["contract"] for op, entry in json.loads(snapshot)["ops"].items()}
    assert all(pinned.get(v["op"]) == v["contract"] for v in json.loads(committed)["ops"])
    assert _base_requests(capsys, committed, snapshot) == (0, ["no stable contract change"])
    # A base from before the vectors existed has no request to check.
    assert _base_requests(capsys, None, snapshot) == (0, ["no stable contract change"])


def test_a_base_request_this_build_refuses_fails(capsys: pytest.CaptureFixture[str]) -> None:
    code, lines = _base_requests(
        capsys,
        _vectors(
            ("search.query", "top_k", {"query": "x", "top_k": "many"}),
            ("search.query", "query", {"query": "x"}),
            ("x.read", "q", {"q": "a"}),
        ),
        _pinned({"search.query": 1, "x.read": 1}),
    )
    assert code == 1
    assert len(lines) == 2
    assert lines[0].startswith(
        "base request of search.query (field top_k) is refused by this build: top_k: "
    )
    assert (
        lines[1] == "base request of x.read (field q) is refused by this build: it serves no x.read"
    )
    # Without the flag the gate reads no vectors.
    git = _Git(_files(_snap(), _snap()))
    git.files[("base", VECTORS)] = _vectors(("x.read", "q", {"q": "a"}))
    assert main(["--base", "base", "--head", "head"], "", git) == 0


def test_the_base_requests_are_read_at_the_merge_base(capsys: pytest.CaptureFixture[str]) -> None:
    """A request the base branch added since the fork is not the pull request's to take."""
    snapshot = _pinned({"x.read": 1})
    files = {("fork", SNAPSHOT): snapshot, ("head", SNAPSHOT): snapshot}
    git = _Git({**files, ("head", DEPRECATIONS_FILE): _rows()}, fork="fork")
    git.files[("base", VECTORS)] = _vectors(("x.read", "q", {"q": "a"}))
    argv = ["--base", "base", "--head", "head", "--check-base-requests"]
    assert main(argv, "", git) == 0
    git.files[("fork", VECTORS)] = git.files[("base", VECTORS)]
    assert main(argv, "", git) == 1
    assert "it serves no x.read" in capsys.readouterr().err


def test_a_raised_contract_may_refuse_a_base_request() -> None:
    """A base request without a field the head requires, as when a contract rise makes
    `query` required, is refused only while the op keeps the base's contract; an op that
    left the stable set is not held to its base requests either."""
    vectors = _vectors(
        ("search.query", "snippet_chars", {"snippet_chars": 80}),
        ("x.read", "q", {"q": "a"}),
    )

    def errors(contracts: dict[str, int]) -> list[str]:
        git = _Git({("base", VECTORS): vectors, ("head", SNAPSHOT): _pinned(contracts)})
        return base_request_errors("base", "head", git)

    assert errors({"search.query": 2}) == []
    assert errors({"search.query": 1}) == [
        "base request of search.query (field snippet_chars) is refused by this build: "
        "query: Field required"
    ]


def test_a_base_request_goes_beside_its_op_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request is validated beside the identity keys its op's input takes, as the
    generator validated it: an input that refuses unknown keys and takes no `agent` takes
    its requests, which the client's identity, `agent` among it, would refuse."""

    class Closed(KnowledgeGetInput):
        model_config = ConfigDict(extra="forbid")

    op = dataclasses.replace(registry.OPERATIONS_BY_NAME["knowledge.get"], input_model=Closed)
    monkeypatch.setattr(registry, "ALL_OPERATIONS", (op,))
    vectors = _vectors(("knowledge.get", "source_uri", {"source_uri": "https://example.com/a"}))
    git = _Git({("base", VECTORS): vectors, ("head", SNAPSHOT): _pinned({"knowledge.get": 1})})
    assert base_request_errors("base", "head", git) == []
    with pytest.raises(ValueError, match="agent"):
        Closed.model_validate({**json.loads(vectors)["identity"], "source_uri": "a"})


def _literal(row: Deprecation) -> str:
    """`row` as a call with literal arguments, as `deprecations.py` writes one."""
    args = ", ".join(f"{f.name}={getattr(row, f.name)!r}" for f in dataclasses.fields(row))
    return f"Deprecation({args}),"


@pytest.mark.parametrize("released", [True, False], ids=["released", "not released"])
def test_the_rise_of_the_labelling_writes_passes_only_on_rows_released_before_it(
    capsys: pytest.CaptureFixture[str], released: bool
) -> None:
    """The base serves `label_unchecked_reason` at contract 1 on each op whose row names it,
    by itself or among the paths a bulk entry's change removes; the release before carries
    those rows as `deprecated`. Without them the gate refuses the rise."""
    reason = "label_unchecked_reason"
    head = (REPO_ROOT / SNAPSHOT).read_text(encoding="utf-8")
    text = (REPO_ROOT / DEPRECATIONS_FILE).read_text(encoding="utf-8")
    rows = read_rows(text)
    gone = {r.op: (r.field,) for r in rows if r.field == reason}
    gone |= {r.op: r.removes for r in rows if any(p.endswith(f".{reason}") for p in r.removes)}
    base = json.loads(head)
    for op, paths in gone.items():
        base["ops"][op]["contract"] = 1
        base["ops"][op]["output"] |= dict.fromkeys(paths, {"required": False, "type": ["string"]})
    tag = [
        dataclasses.replace(r, status="deprecated") if r.field == reason else r
        for r in rows
        if released or r.field != reason
    ]
    git = _Git(_files(json.dumps(base), head, head_rows=text, tag_rows=_rows(*map(_literal, tag))))
    ops = sorted(gone)
    entry = (
        ", ".join(f"`{op}`" for op in ops) + " contract 2: a bot's write that declares nothing "
        "after reading nothing is refused 422 `derivation_required`."
    )
    code, lines = _gate(capsys, git, _body("Backward Incompatible Change", entry))
    if released:
        assert (code, lines) == (0, [f"stable contract changes: {', '.join(ops)}"])
    else:
        assert code == 1
        assert lines == [
            f"`{r.op}` contract 2: {reason} has no contract 2 deprecation row in v1.2.0; announce "
            "it a minor release ahead"
            for r in sorted(rows, key=lambda r: r.op)
            if r.field == reason
        ]
