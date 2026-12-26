"""The input fields no hand-written Python SDK method can send, held to a baseline.

The SDK reaches an op two ways. The generated `agent.client.<group>.<method>`
takes the op's body type and sends every field. A hand-written client method
(`agent.memory`, `agent.knowledge`, ...) builds the body from its own keyword
parameters, so a field added to an op's input reaches it only when someone adds
a parameter. This census lists, for every op a hand-written method posts through
a `/v1/<op>` string literal or a module-level name bound to one, the input
fields none of those methods can send, and fails when the list differs from
`sdk_py_field_census.json` beside this file.

What the census cannot see:

- A method that posts a bare op name through a helper is not in the index:
  `TasksClient._post`, `BriefsClient._post`, and `InstanceClient` through
  `Agent.call`.
- The comparison is by name. A string in a method body that equals a field name
  counts as sendable, even when the method only reads that key from the answer.
- Only top-level input fields are compared: not nested keys, not the values a
  field takes, not the answer.
"""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import get_type_hints

from loom import ops
from loom.client import OpsClient

from scripts.codegen.op_reach_census import _SDK_DIR, _files, _sdk_index
from scripts.codegen.sdk_py_client_gen import split_op
from scripts.gates import ratchet
from server.core.paths import REPO_ROOT
from server.operations.registry import ALL_OPERATIONS

BASELINE = REPO_ROOT / "tests/unit/sdk_py_field_census.json"

# Generated modules directly under the SDK package: two send every field of the
# body type, and the op table holds no method.
_GENERATED = frozenset({"client.py", "admin_routes.py", "ops.py"})
# The Agent and the Transport stamp these on every call.
_IDENTITY = frozenset({"org", "namespace", "agent", "consumer", "user_id", "session_id", "run_id"})

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _wire_fields(op: str) -> set[str] | None:
    """The input fields of `op`; None for a name the op table lacks (a route)."""
    spec = ops.OPS.get(op)
    if spec is None:
        return None
    return set(get_type_hints(getattr(ops, spec.body)))


def _statements(fn: _Function) -> list[ast.stmt]:
    """The body of `fn` without its docstring."""
    return fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body


def _names(fn: _Function) -> set[str]:
    """The names `fn` can use as a body key: its parameters and the strings in its body."""
    args = fn.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} - {"self"}
    for statement in _statements(fn):
        names |= {
            node.value
            for node in ast.walk(statement)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
    return names


def _helpers(
    fn: _Function, methods: dict[str, _Function], functions: dict[str, _Function]
) -> list[_Function]:
    """The private helpers the body of `fn` calls: `self._x(...)` of its own class
    and `_x(...)` of its own module."""
    found = []
    for statement in _statements(fn):
        for node in ast.walk(statement):
            if not isinstance(node, ast.Call):
                continue
            func, helper = node.func, None
            if isinstance(func, ast.Name):
                helper = functions.get(func.id)
            elif (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "self"
            ):
                helper = methods.get(func.attr)
            if helper is not None and helper.name.startswith("_"):
                found.append(helper)
    return found


def _forwards_keywords(fn: _Function) -> bool:
    """`fn` declares `**name` and its body reads `name`, so any field can ride it."""
    kwarg = fn.args.kwarg
    return kwarg is not None and any(
        isinstance(node, ast.Name) and node.id == kwarg.arg and isinstance(node.ctx, ast.Load)
        for statement in _statements(fn)
        for node in ast.walk(statement)
    )


def missing_rows(
    root: Path, wire_fields: Callable[[str], set[str] | None] = _wire_fields
) -> set[str]:
    """One `<op>::<field>` for every input field of an op that no hand-written
    method posting the op can send."""
    classes, _ = _sdk_index(root)
    sendable: dict[str, set[str]] = {}
    forwarded: set[str] = set()
    package = root / _SDK_DIR
    for path in _files(root, _SDK_DIR, (".py",)):
        if path.parent == package and path.name in _GENERATED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = {node.name: node for node in tree.body if isinstance(node, _Function)}
        for cls in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)):
            posted = classes.get(cls.name, {})
            methods = {node.name: node for node in cls.body if isinstance(node, _Function)}
            for fn in (node for node in cls.body if isinstance(node, _Function)):
                if fn.name not in posted:
                    continue
                names = _names(fn)
                # One level deep: a helper's own helpers are not followed.
                for helper in _helpers(fn, methods, functions):
                    names |= _names(helper)
                for op in posted[fn.name]:
                    sendable.setdefault(op, set()).update(names)
                    # Read on the method only: a helper that takes `**options`
                    # receives the fixed list its caller passes.
                    if _forwards_keywords(fn):
                        forwarded.add(op)
    rows: set[str] = set()
    for op, names in sendable.items():
        fields = wire_fields(op)
        if fields is None or op in forwarded:
            continue
        rows |= {f"{op}::{field}" for field in fields - _IDENTITY - names}
    return rows


def difference(found: set[str], baseline: set[str]) -> str:
    """Why `found` is not `baseline`, with the edit that settles it; empty when equal."""
    add, gone = sorted(found - baseline), sorted(baseline - found)
    if not add and not gone:
        return ""
    lines = [
        "A row of tests/unit/sdk_py_field_census.json is `<op>::<field>`: an input field "
        "of the op that no hand-written method posting it can send.",
    ]
    if add:
        lines += [
            "",
            "Found and not in the baseline. For each row, give the method a keyword-only "
            "parameter that sends the field when set, or add the row when the method "
            "leaves the field to `agent.client`:",
            *(f'  "{row}": 1,' for row in add),
        ]
    if gone:
        lines += [
            "",
            "In the baseline and not found: a method sends the field now, or the op no "
            "longer takes it. Delete each row:",
            *(f"  {row}" for row in gone),
        ]
    return "\n".join(lines)


# ------------------------------------------------------------------ the tree


def test_the_baseline_lists_every_field_no_hand_written_method_can_send() -> None:
    """Fails when an op gains an input field no hand-written method can send, or when
    a row outlives the field or the gap it records."""
    # An index that finds nothing would pass against an emptied baseline.
    assert _sdk_index(REPO_ROOT)[0]["MemoryClient"]["set"] == {"memory.set"}
    message = difference(missing_rows(REPO_ROOT), set(ratchet.load_baseline(BASELINE)))
    assert not message, message


def test_pinned_ops_are_reached() -> None:
    """Every op with a contract is in the op table with that contract and has a method on
    `agent.client`, which sends every field of its body: no field of a stable op waits on a
    hand-written parameter."""
    groups = get_type_hints(OpsClient)
    pinned = [op for op in ALL_OPERATIONS if op.contract]
    assert pinned
    for op in pinned:
        assert ops.OPS[op.name].contract == op.contract, op.name
        group, method = split_op(op.name)
        assert callable(getattr(groups[group], method, None)), op.name


def test_the_baseline_is_in_the_form_write_baseline_writes(tmp_path: Path) -> None:
    """Fails on a hand edit that reorders the rows or gives one a count: a diff of
    the baseline then shows more than the rows that moved."""
    rows = ratchet.load_baseline(BASELINE)
    assert set(rows.values()) == {1}
    canonical = tmp_path / BASELINE.name
    ratchet.write_baseline(canonical, rows)
    assert BASELINE.read_text(encoding="utf-8") == canonical.read_text(encoding="utf-8")


# ------------------------------------------------------------------ the message


def test_a_difference_prints_the_rows_to_add_and_the_rows_to_delete() -> None:
    """Fails when the message omits a row, the edit for it or the way out."""
    both = difference({"thing.do::a", "thing.do::b"}, {"thing.do::b", "thing.do::c"})
    add_line, delete_sentence = '  "thing.do::a": 1,', "In the baseline and not found"
    assert add_line in both.splitlines()
    assert both.index(add_line) < both.index(delete_sentence) < both.index("thing.do::c")
    assert "no hand-written method posting it can send" in both
    assert "give the method a keyword-only parameter that sends the field when set" in both
    assert "add the row when the method leaves the field to `agent.client`" in both
    assert "a method sends the field now, or the op no longer takes it" in both
    assert "thing.do::b" not in both

    only_add = difference({"thing.do::a"}, set())
    assert add_line in only_add.splitlines()
    assert delete_sentence not in only_add

    only_delete = difference(set(), {"thing.do::c"})
    assert "  thing.do::c" in only_delete.splitlines()
    assert "Found and not in the baseline" not in only_delete
    assert "keyword-only" not in only_delete

    assert difference({"thing.do::a"}, {"thing.do::a"}) == ""
    assert difference(set(), set()) == ""


# ------------------------------------------------------------------ the scan


def _sdk_tree(root: Path, files: dict[str, str]) -> Path:
    """A synthetic checkout under `root` whose SDK package holds `files`."""
    for name, source in files.items():
        path = root / _SDK_DIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    return root


def _fields(*names: str) -> Callable[[str], set[str] | None]:
    return lambda _op: set(names)


def test_a_parameter_or_a_key_in_the_body_can_be_sent_and_a_docstring_word_cannot(
    tmp_path: Path,
) -> None:
    """Fails when a parameter or a body key is not read, or when a field a docstring
    names counts as sent."""
    root = _sdk_tree(
        tmp_path,
        {
            "thing.py": '''
            class ThingClient:
                async def do(self, a):
                    """c"""
                    payload = dict(a=a)
                    payload["b"] = 1
                    return await self._t.post("/v1/thing.do", payload)
            ''',
        },
    )
    assert missing_rows(root, _fields("org", "namespace", "a", "b", "c")) == {"thing.do::c"}


def test_a_private_helper_is_read_one_level_deep(tmp_path: Path) -> None:
    """Fails when a private helper of the class or the module is not read, or when a
    helper's helper or a public function is."""
    root = _sdk_tree(
        tmp_path,
        {
            "thing.py": """
            def _fields():
                return ["in_module_helper"]

            def _deeper():
                return ["in_helper_of_helper"]

            def fields():
                return ["in_public_function"]

            class ThingClient:
                def _body(self):
                    return dict.fromkeys(["in_method_helper", *_deeper()])

                async def do(self):
                    payload = dict.fromkeys([*self._body(), *_fields(), *fields()])
                    return await self._t.post("/v1/thing.do", payload)
            """,
        },
    )
    wire_fields = _fields(
        "in_method_helper", "in_module_helper", "in_helper_of_helper", "in_public_function"
    )
    assert missing_rows(root, wire_fields) == {
        "thing.do::in_helper_of_helper",
        "thing.do::in_public_function",
    }


def test_keywords_forwarded_by_the_method_leave_nothing_missing(tmp_path: Path) -> None:
    """Fails when a method that forwards its keywords still gets rows, or when
    keywords a helper takes, or a method never reads, close an op's rows."""
    forwarding = _sdk_tree(
        tmp_path / "forwarding",
        {
            "thing.py": """
            class ThingClient:
                async def do(self, a, **extra):
                    payload = dict(a=a)
                    payload.update(extra)
                    return await self._t.post("/v1/thing.do", payload)
            """,
        },
    )
    assert missing_rows(forwarding, _fields("a", "b")) == set()

    through_a_helper = _sdk_tree(
        tmp_path / "helper",
        {
            "thing.py": """
            class ThingClient:
                def _payload(self, a, **options):
                    return dict(a=a, **options)

                async def do(self, a):
                    return await self._t.post("/v1/thing.do", self._payload(a))
            """,
        },
    )
    assert missing_rows(through_a_helper, _fields("a", "b")) == {"thing.do::b"}

    never_read = _sdk_tree(
        tmp_path / "unread",
        {
            "thing.py": """
            class ThingClient:
                async def do(self, a, **extra):
                    return await self._t.post("/v1/thing.do", dict(a=a))
            """,
        },
    )
    assert missing_rows(never_read, _fields("a", "b")) == {"thing.do::b"}


def test_two_methods_of_one_op_are_read_together(tmp_path: Path) -> None:
    """Fails when a field one method of an op sends is a row because another method
    of the op, in the class or in another class, does not send it."""
    root = _sdk_tree(
        tmp_path,
        {
            "thing.py": """
            class ThingClient:
                async def do(self, a):
                    return await self._t.post("/v1/thing.do", dict(a=a))

                async def do_with_b(self, b):
                    return await self._t.post("/v1/thing.do", dict(b=b))
            """,
            "batch.py": """
            class _Batch:
                async def flush(self, c):
                    return await self._t.post("/v1/thing.do", dict(c=c))
            """,
        },
    )
    assert missing_rows(root, _fields("a", "b", "c", "d")) == {"thing.do::d"}


def test_identity_keys_generated_modules_and_routes_are_left_out(tmp_path: Path) -> None:
    """Fails when a key the Agent stamps is a row, when a generated module of the
    package is read or a module of that name below it is not, or when a posted
    route gets rows."""
    method = """
            class {cls}:
                async def call(self):
                    return await self._t.post("/v1/{op}", dict())
            """
    root = _sdk_tree(
        tmp_path,
        {
            "client.py": method.format(cls="GeneratedOps", op="generated.client"),
            "admin_routes.py": method.format(cls="AdminRoutes", op="generated.admin"),
            "ops.py": method.format(cls="OpTable", op="generated.table"),
            "sub/client.py": method.format(cls="SubClient", op="sub.call"),
            "thing.py": method.format(cls="ThingClient", op="thing.do")
            + method.format(cls="FileClient", op="thing.route"),
        },
    )

    def wire_fields(op: str) -> set[str] | None:
        return None if op == "thing.route" else {*_IDENTITY, "x"}

    assert _IDENTITY == {
        "org",
        "namespace",
        "agent",
        "consumer",
        "user_id",
        "session_id",
        "run_id",
    }
    assert missing_rows(root, wire_fields) == {"sub.call::x", "thing.do::x"}
