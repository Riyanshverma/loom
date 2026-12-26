"""The repository registry's census: every function whose statement names `loom.code_repos`,
directly or through a constant of its module, and how it reads under the Postgres
authority, where the ClickHouse table is the head's mirror without the sealed token
(`server.core.pg_code_repos`):

- `pg`: a statement on the Postgres head; `copy`: the boot copy's read of its source, under
  `source_read`;
- `ch_only`: a ClickHouse statement behind the function's own `pg.enabled()` branch, the
  head standing in for it under Postgres;
- `orgs`: a read of the mirror under a declared `orgs` scope (the barrier);
- `journal`: each naming of the table is the table argument of a
  `governance_journal.governed_write`, whose stored-row read is on the head under Postgres
  (`governance_fields.TABLE_KEYS`); a statement the write runs is in a function listed on
  its own, never inline in a lambda;
- `mention`: a table list, no statement on it.

A site is keyed `<path>::<function>`, a nested function by its enclosing functions
(`insert_code_repo_row.write`), and makes its kind's marking call (`pg.enabled()`,
`source_read`, the `orgs` scope) in its own body, not in a nested function. A new site
fails until it is listed: under Postgres no ClickHouse statement reads the mirror for a
column it does not hold, or behind no barrier."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

from server.core.governance_fields import TABLE_KEYS

ROOT = Path(__file__).resolve().parents[2]
_NAMED = re.compile(r"loom\.code_repos(?!\w)")

SITES = {
    # An absorb's mark of each org whose repositories its Postgres copy landed.
    "server/cli/consolidate_pg.py::_rebuild": "pg",
    "server/cli/instance_export.py::_left_behind": "ch_only",
    # The heads `loom reconcile` rebuilds a mirror of, keyed by table; the rebuild's
    # statements are `pg_mirrors.rebuild`'s, which reads the head and writes the mirror.
    "server/cli/journal_replay.py::rebuild_mirrors": "mention",
    "server/code/app/index/repo_registry.py::upsert_access": "journal",
    "server/code/app/index/retire.py::code_tables_keyed_by_namespace": "mention",
    "server/code/store/index/code_repos.py::registry_rows": "ch_only",
    "server/code/store/index/code_repos.py::active_code_repo_counts": "ch_only",
    "server/code/store/index/code_repos.py::code_repo_row": "ch_only",
    "server/code/store/index/code_repos.py::is_registered_repository": "ch_only",
    "server/code/store/index/code_repos.py::registered_repository_namespaces": "ch_only",
    "server/code/store/index/code_repos.py::insert_code_repo_row": "journal",
    "server/code/store/index/code_repos.py::insert_code_repo_row.write": "ch_only",
    "server/code/store/index/code_repos.py::deactivate_code_repo": "journal",
    "server/code/store/index/code_repos.py::_deactivate": "ch_only",
    "server/code/store/index/code_repos.py::decide_inheritance": "journal",
    "server/code/store/index/code_repos.py::_decide_inheritance": "ch_only",
    # The backup groups' table lists, read for a table's group.
    "server/core/backup_groups.py::group_of": "mention",
    "server/core/backup_groups.py::listed": "mention",
    # The governance inventories, keyed by table.
    "server/core/governance_fields.py::_settled": "mention",
    "server/core/governance_fields.py::_rules": "mention",
    "server/core/governance_fields.py::unclassified_fields": "mention",
    "server/core/governance_fields.py::_carried": "mention",
    "server/core/governance_fields.py::_unnamed_redo": "mention",
    "server/core/governance_fields.py::_column_default": "mention",
    "server/core/governance_fields.py::_committed": "mention",
    "server/core/governance_fields.py::_rewritten": "mention",
    "server/core/governance_fields.py::record_key": "mention",
    "server/core/governance_fields.py::rows_by_key": "mention",
    "server/core/pg_code_repos.py::head_values": "mention",
    "server/core/pg_code_repos.py::registry_rows": "pg",
    "server/core/pg_code_repos.py::active_counts": "pg",
    "server/core/pg_code_repos.py::row": "pg",
    "server/core/pg_code_repos.py::is_registered": "pg",
    "server/core/pg_code_repos.py::registered_namespaces": "pg",
    "server/core/pg_code_repos.py::restricted": "pg",
    "server/core/pg_code_repos.py::active_entries": "pg",
    "server/core/pg_code_repos.py::_read_keys": "pg",
    "server/core/pg_code_repos.py::_upsert_sql": "pg",
    "server/core/pg_code_repos.py::put": "pg",
    "server/core/pg_code_repos.py::change_access": "pg",
    "server/core/pg_code_repos.py::decide_inheritance": "pg",
    "server/core/pg_code_repos.py::deactivate": "pg",
    "server/core/pg_code_repos.py::_copy_page": "pg",
    "server/core/pg_code_repos.py::copy_step.page": "copy",
    "server/erasure/store/census.py::classified_tables": "mention",
    "server/erasure/store/org_scope.py::pg_counts": "pg",
    "server/erasure/store/steps_pg.py::pg_holds_namespace": "pg",
    "server/identity/store/namespace_census.py::in_use": "orgs",
    "server/insights/store/sql_access.py::restricted": "ch_only",
}
KINDS = ("pg", "copy", "ch_only", "orgs", "journal", "mention")


def _docstrings(tree: ast.AST) -> set[int]:
    kinds = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    return {
        id(n.body[0].value)
        for n in ast.walk(tree)
        if isinstance(n, kinds) and n.body and isinstance(n.body[0], ast.Expr)
    }


def _names_table(node: ast.AST, docs: set[int]) -> bool:
    return any(
        isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and id(n) not in docs
        and bool(_NAMED.search(n.value))
        for n in ast.walk(node)
    )


_Function = ast.FunctionDef | ast.AsyncFunctionDef


class _Site(NamedTuple):
    fn: _Function
    naming: list[ast.Constant | ast.Name]  # its own nodes that name the table


def _functions(node: ast.AST, prefix: str = "") -> Iterator[tuple[str, _Function]]:
    """Every function under `node`, named through its enclosing functions (a class adds
    nothing, so a method is its name)."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _Function):
            yield f"{prefix}{child.name}", child
            yield from _functions(child, f"{prefix}{child.name}.")
        else:
            yield from _functions(child, prefix)


def _own(fn: _Function) -> list[ast.AST]:
    """`fn`'s nodes outside its nested functions; a lambda is not one, so its body is
    `fn`'s."""
    inner = {
        id(n) for f in ast.walk(fn) if isinstance(f, _Function) and f is not fn for n in ast.walk(f)
    }
    return [n for n in ast.walk(fn) if id(n) not in inner]


def _file_sites(tree: ast.Module, path: str) -> dict[str, _Site]:
    docs = _docstrings(tree)
    constants = {
        t.id
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        and node.value is not None
        and _names_table(node.value, docs)
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(t, ast.Name)
    }
    out: dict[str, _Site] = {}
    for name, fn in _functions(tree):
        naming = [
            n
            for n in _own(fn)
            if (isinstance(n, ast.Constant) and _names_table(n, docs))
            or (isinstance(n, ast.Name) and n.id in constants)
        ]
        if naming:
            key = f"{path}::{name}"
            assert key not in out, f"two functions are keyed {key}"
            out[key] = _Site(fn, naming)
    return out


@functools.cache
def _sites() -> dict[str, _Site]:
    out: dict[str, _Site] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        out |= _file_sites(ast.parse(path.read_text()), path.relative_to(ROOT).as_posix())
    return out


def _outside_governed_writes(site: _Site) -> list[str]:
    """The site's namings of the table that are not the table argument of a
    `governance_journal.governed_write`, such as a statement in a lambda it passes."""
    tables = {
        id(n.args[0])
        for n in _own(site.fn)
        if isinstance(n, ast.Call)
        and ast.unparse(n.func) == "governance_journal.governed_write"
        and n.args
    }
    return [ast.unparse(n) for n in site.naming if id(n) not in tables]


# The start of the call that marks a site of each kind; `pg`, `journal` and `mention` carry
# no marker.
_MARKERS = {
    "ch_only": "pg.enabled()",
    "copy": "pg_mirrors.source_read()",
    "orgs": "pg_mirrors.reading(pg_mirrors.orgs(",
}


def _marked(site: _Site, kind: str) -> bool:
    """Whether the site makes its kind's marking call itself: a call inside a nested
    function is that function's, never the site's."""
    marker = _MARKERS.get(kind)
    return marker is None or any(
        isinstance(n, ast.Call) and ast.unparse(n).startswith(marker) for n in _own(site.fn)
    )


def test_every_statement_on_the_registry_is_listed() -> None:
    found = _sites()
    assert sorted(found.keys() - SITES.keys()) == [], (
        "a function names loom.code_repos: list it in SITES with how it reads under the "
        "Postgres authority"
    )
    assert sorted(SITES.keys() - found.keys()) == [], "a SITES entry names no such statement"
    assert set(SITES.values()) <= set(KINDS)


def test_a_clickhouse_statement_runs_behind_a_mode_branch_or_a_barrier() -> None:
    # A governed write's stored-row read: the head, not the mirror, which holds no token.
    assert TABLE_KEYS["loom.code_repos"].in_postgres
    found = _sites()
    for site, kind in SITES.items():
        assert _marked(found[site], kind), site
        if kind == "journal":
            assert _outside_governed_writes(found[site]) == [], site


_LAMBDA_WRITE = """
async def insert(self, row):
    await governance_journal.governed_write(
        "loom.code_repos", [row], lambda: self._ch.insert("loom.code_repos", [row])
    )
"""
_CONSTANT_LAMBDA_WRITE = """
TABLE = "loom.code_repos"

async def insert(self, row):
    await governance_journal.governed_write(TABLE, [row], lambda: self._ch.insert(TABLE, [row]))
"""
_NESTED_WRITE = """
async def insert(self, row):
    async def write():
        if pg.enabled():
            return await pg_code_repos.put(row)
        await self._ch.insert("loom.code_repos", [row])

    await governance_journal.governed_write("loom.code_repos", [row], write)
"""
_NESTED_MARKER = """
async def rows(self, org):
    async def head():
        {marker}
            return await pg_code_repos.registry_rows()

    return await self._ch.query_all("SELECT * FROM loom.code_repos")
"""


def test_a_journal_site_wraps_its_statement_in_a_site_of_its_own() -> None:
    """A lambda's statement is the journal function's own, outside the governed write's
    table argument; a nested function's is a site keyed under its enclosing function."""
    lambda_form = _file_sites(ast.parse(_LAMBDA_WRITE), "m.py")
    assert list(lambda_form) == ["m.py::insert"]
    assert _outside_governed_writes(lambda_form["m.py::insert"]) == ["'loom.code_repos'"]
    constant_form = _file_sites(ast.parse(_CONSTANT_LAMBDA_WRITE), "m.py")
    assert _outside_governed_writes(constant_form["m.py::insert"]) == ["TABLE"]

    nested_form = _file_sites(ast.parse(_NESTED_WRITE), "m.py")
    assert sorted(nested_form) == ["m.py::insert", "m.py::insert.write"]
    assert _outside_governed_writes(nested_form["m.py::insert"]) == []
    assert _marked(nested_form["m.py::insert.write"], "ch_only")


@pytest.mark.parametrize(
    ("kind", "marker"),
    [
        ("ch_only", "if pg.enabled():"),
        ("copy", "with pg_mirrors.source_read():"),
        ("orgs", "with pg_mirrors.reading(pg_mirrors.orgs([org])):"),
    ],
)
def test_a_marker_in_a_nested_function_does_not_mark_the_enclosing_one(
    kind: str, marker: str
) -> None:
    """A ClickHouse read whose marking call sits only in a nested function runs outside it,
    so the census refuses the read's site; the nested function, which makes the call in its
    own body, is marked."""
    tree = ast.parse(_NESTED_MARKER.format(marker=marker))
    sites = _file_sites(tree, "m.py")
    assert list(sites) == ["m.py::rows"]
    assert not _marked(sites["m.py::rows"], kind)
    head = dict(_functions(tree))["rows.head"]
    assert _marked(_Site(head, []), kind)


_TWO_CLASSES = """
class A:
    def f(self):
        return "loom.code_repos"

class B:
    def f(self):
        return "loom.code_repos"
"""


def test_two_functions_keyed_alike_fail_the_census() -> None:
    """A class adds nothing to a key, so two methods of one name in one file would share
    one; the census refuses rather than keep the last."""
    with pytest.raises(AssertionError, match=re.escape("two functions are keyed m.py::f")):
        _file_sites(ast.parse(_TWO_CLASSES), "m.py")
