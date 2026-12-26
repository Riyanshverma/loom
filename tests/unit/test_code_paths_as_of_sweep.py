"""Every answer of the code plane makes its freshness block across its reads.

`index_as_of` says what the index is at the moment it is called. An answer reads its
rows before that, so for an entry another Loom instance indexes it reads the entry's
state before its first read and hands that read's watch to the block (`since`).
`as_of_watch` in `server/code/app/common.py` does that, and this sweep holds every other
reference to `index_as_of` in the server to a call with a `since` other than a literal
None: a handler that calls it on its own, or imports it under another name, makes a
block that says nothing of the rows the handler read.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
# (file under server/, function) -> why its direct call stands for no rows read before it
DIRECT = {
    ("code/app/common.py", "_trace_as_of"): (
        "the stamp of a trace row, written after the answer: it describes no rows returned"
    ),
    ("code/app/common.py", "start"): (
        "the block of an entry indexed here, started beside the answer's reads: such an "
        "entry has no shipment state to read before them"
    ),
    ("code/app/common.py", "_make"): (
        "the block of an entry indexed here, made after the answer's reads, or read again "
        "after them when the head read beside them changed or left the cache while the "
        "answer was read"
    ),
    ("code/app/draft_doc.py", "handle_code_draft_doc"): (
        "the head a refusal names and the drafts start from, which for an entry another "
        "Loom instance indexes is the call's read before; the block it serves is made by "
        "`across.after()` once the drafts are read"
    ),
    ("code/app/files.py", "handle_code_files"): (
        "the answer for a path outside the indexed prefixes: it reads no index row"
    ),
    ("code/app/grep.py", "_code_grep"): (
        "the answer for a path outside the indexed prefixes: it reads no index row"
    ),
    ("code/app/search/handler.py", "_not_covered_answer"): (
        "the answer for a path outside the indexed prefixes: it reads no index row"
    ),
}


def _functions(tree: ast.AST) -> dict[int, str]:
    """Every node's id -> the name of the innermost function that holds it."""
    held: dict[int, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = name
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name
            held[id(child)] = inner
            walk(child, inner)

    walk(tree, "")
    return held


def _since(keyword: ast.keyword) -> bool:
    """A `since` argument that may carry a watch: not a literal None."""
    literal_none = isinstance(keyword.value, ast.Constant) and keyword.value.value is None
    return keyword.arg == "since" and not literal_none


def _direct_references(tree: ast.AST) -> list[str]:
    """The function of each import of `index_as_of` under another name, then of each
    reference to it that is not called with `since`, or is called with `since=None`."""
    through = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and any(_since(k) for k in node.keywords)
    }
    held = _functions(tree)
    renamed = [
        held[id(node)]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if alias.name.split(".")[-1] == "index_as_of" and alias.asname not in (None, alias.name)
    ]
    return renamed + [
        held[id(node)]
        for node in ast.walk(tree)
        if (
            (isinstance(node, ast.Name) and node.id == "index_as_of")
            or (isinstance(node, ast.Attribute) and node.attr == "index_as_of")
        )
        and id(node) not in through
    ]


def test_every_freshness_block_is_made_across_the_reads_of_its_answer() -> None:
    found: Counter[tuple[str, str]] = Counter()
    for file in sorted(SERVER.rglob("*.py")):
        tree = ast.parse(file.read_text())
        for function in _direct_references(tree):
            found[(file.relative_to(SERVER).as_posix(), function)] += 1
    # one direct call in each function listed, two in `_make`, and no other anywhere in
    # the server
    assert dict(found) == {**dict.fromkeys(DIRECT, 1), ("code/app/common.py", "_make"): 2}
    assert all(DIRECT.values())


def test_the_sweep_sees_a_block_made_on_its_own() -> None:
    """The sweep's own cases: an import under another name, a bare call, a
    module-qualified one, a reference handed on and a call with `since=None` are found, a
    call with a `since` that may carry a watch is not."""
    source = """
from server.code.app.common import index_as_of as block_of

async def bare(repo, org, ns):
    return await index_as_of(repo, org, ns)

async def qualified(repo, org, ns):
    return await common.index_as_of(repo, org, ns)

async def handed(repo, org, ns):
    return await asyncio.ensure_future(index_as_of(repo, org, ns))

async def nothing_before(repo, org, ns):
    return await index_as_of(repo, org, ns, since=None)

async def across(repo, org, ns, watch):
    return await index_as_of(repo, org, ns, since=watch), await common.index_as_of(
        repo, org, ns, since=watch
    )
"""
    found = _direct_references(ast.parse(source))
    assert found == ["", "bare", "qualified", "nothing_before", "handed"]


def test_a_module_that_resolves_at_commit_confirms_it_after_its_reads() -> None:
    """`at_commit.resolve` finds an entry another Loom instance indexes at its head before
    the answer reads a row; `at_commit.confirm` asks again after the last one. A module
    that resolves a commit and never confirms it serves the head over whatever a shipment
    wrote in between."""
    app = SERVER / "code" / "app"
    resolving, confirming = set(), set()
    for file in sorted(app.rglob("*.py")):
        text = file.read_text()
        name = file.relative_to(app).as_posix()
        if "at_commit.resolve(" in text:
            resolving.add(name)
        if "at_commit.confirm(" in text:
            confirming.add(name)
    assert resolving == {"coverage.py", "lead.py", "symbol/gate.py", "symbol/symbol.py", "why.py"}
    # code.why needs no confirm: `confirm` checks only an entry another Loom instance
    # indexes, and code.why's blame has no git mirror for such an entry, so it answers
    # `window_unresolved` before it reads the path's index rows. The indexed head it reads
    # first goes only to the mirror lookup, which returns before using it.
    assert resolving - {"why.py"} <= confirming
