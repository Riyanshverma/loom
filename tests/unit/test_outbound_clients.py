"""Every server sender checks the outbound host allowlist: an AST walk of server/ (the
commands under server/cli/ run on an operator's machine, not in a server process).

- An httpx client is built only by `server/clients/_http.py` and `server/core/hosts.py`,
  whose clients run `hosts.egress_hook` first, but for `own_address_client`, which sends
  only to the deployment's own public address. Nothing calls httpx's module-level helpers
  (`httpx.get`, `httpx.stream` and the rest), which send through a client of their own.
- Outside a live engine, a pinned send (the `sni_hostname` extension), which the hook does
  not check again, is made only where the same function vetted its host (`pinned_target` or
  `vet_host`). A live engine's pinned send is a client call whose URL argument begins with
  the base URL of a target it was passed, under that target's pin host. Only the engine's
  target maker makes a target, from the pin it was passed and a base URL built on that pin's
  address. The target class and `Pinned` are plain frozen dataclasses with slots (one
  decorator, no base or metaclass), the target class holds only its fields, and no class
  extends either; the other target builders pass their own pin on; each function that
  builds a target took the pin, once, from `registrations.pin` or `checklist.reach`, which
  vet its host (`vet_host_addresses`), and returns on a refused pin before building it.
  Those two modules are the ones imported from `server.live.app`, and bound nowhere else.
  No pin is made, no `replace` changes a pin's host or address or a target's pin or base, no
  call calls another call's result or holds a type, no special attribute other than
  `__name__` and `super().__init__`, nor `mro`, is used, `super` is not bound, and no
  builder call sits outside a function. The builders and the target class are only called
  and `Pinned` only annotates; none of them, nor `replace`, `type` or `typing.Type`, is
  passed as a value or imported under another name, and the engine names neither `builtins`
  nor `__builtins__`. No other module reads the engine's private names, or writes or deletes
  any name of the engine or of a module that leads to it, through an import or any chain of
  module-level names other modules bind, or holds a module that leads to the engine other
  than to reach a name in it. These checks also refuse the spellings that would carry a
  target or a pin past them (a partial, a call of a type, a special attribute, a re-exported
  module), so a live engine's sends stay pinned short of `getattr` or another lookup by a
  string (`sys.modules`, `vars()`), `importlib`, `__import__`, a reflection helper
  (`inspect`), a module held in a local or another value, `type` bound under another name in
  another module, a star import, a type-checker override, a patch of the vetters or of a
  module the engine imports (`builtins`, `dataclasses`), a sender other than an httpx
  client's own method or a request hook that rewrites its URL, or a value the checks see
  only as an expression: what follows a target's base in its URL, a base that reads more
  than its pin's address, or a target typed `Any`.
- A module that opens a boto3 client guards it (`guard_boto_client`); the model provider
  that takes only credentials from boto3 sends through the model client.
- The two senders of other libraries, which
  `tests/unit/test_server_senders_follow_no_redirect.py` pins, check before they send.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
_Fn = ast.FunctionDef | ast.AsyncFunctionDef

_FACTORIES = {"server/clients/_http.py", "server/core/hosts.py"}
_CLIENTS = {"AsyncClient", "Client"}
# httpx's sending names: its module-level helpers, each through a client without the hook,
# and a client's own sending methods.
_HELPERS = {"get", "post", "put", "patch", "delete", "head", "options", "stream", "request"}
_SENDERS = _CLIENTS | _HELPERS
_PINNED = {
    "server/auth/issuer_keys.py",
    "server/core/webhooks.py",
    "server/knowledge/app/unfurl.py",
    "server/memory/app/classify.py",
}
_VETTERS = {"pinned_target", "vet_host"}


class _LiveRule(NamedTuple):
    """A live engine's target class, the one function that makes a target (the base URL on
    the pinned address, and the pin), and the functions a caller builds a target with."""

    target_class: str
    target_maker: str
    builders: frozenset[str]


# Each live engine's module and its rule: its sends go to the address of a pin a live
# vetter returned.
_LIVE_PINNED = {
    "server/live/app/engines/promql.py": _LiveRule(
        "_Target", "_target", frozenset({"_target", "_row_target"})
    )
}
# Each live vetter, (module, function), and the test that refuses its pin: the pin's
# `refusal`, or the pin compared with None.
_LIVE_VETTERS = {("registrations", "pin"): "refusal", ("checklist", "reach"): None}
# The package each live vetter's module is imported from.
_LIVE_VETTER_PACKAGE = "server.live.app"
# The names of the builtins module, which holds `type`: a live engine names neither, by
# name, as an attribute or in an import.
_BUILTINS = frozenset({"builtins", "__builtins__"})
# The module that declares `Pinned`, which must be frozen as the target class is.
_PINNED_MODULE = "server/live/app/registrations.py"
# The client methods that take the HTTP method before the URL.
_METHOD_FIRST = {"stream", "request"}
_BOTO_GUARDED = {"server/core/object_store.py", "server/insights/app/analytics_export.py"}
_BOTO_CREDENTIALS_ONLY = {"server/clients/bedrock.py"}
_OTHER_SENDERS = {
    "server/llm/vertex_auth.py": ("_BoundedRequest", "__call__"),
    "server/embedding/local_models.py": ("_EgressChecked", "https_request"),
}


@functools.cache
def _modules() -> tuple[tuple[str, ast.Module], ...]:
    out = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if not name.startswith("server/cli/"):
            out.append((name, ast.parse(path.read_text(encoding="utf-8"))))
    return tuple(out)


def _httpx_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(names bound to the httpx module, names bound to one of its client classes or
    module-level helpers)."""
    modules, senders = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.module == "httpx":
            for alias in node.names:
                if alias.name in _SENDERS:
                    senders.add(alias.asname or alias.name)
    return modules, senders


def _is_client(node: ast.expr, modules: set[str], senders: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return (
            node.attr in _SENDERS and isinstance(node.value, ast.Name) and node.value.id in modules
        )
    return isinstance(node, ast.Name) and node.id in senders


def _client_sites(tree: ast.Module) -> list[int]:
    modules, senders = _httpx_names(tree)
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_client(node.func, modules, senders):
            sites.append(node.lineno)
        elif isinstance(node, ast.ClassDef) and any(
            _is_client(b, modules, senders) for b in node.bases
        ):
            sites.append(node.lineno)
    return sorted(sites)


def _last_name(e: ast.expr) -> str | None:
    """The last name of a name or attribute: `f` of `f` or of `x.f`."""
    return e.attr if isinstance(e, ast.Attribute) else e.id if isinstance(e, ast.Name) else None


def _call_name(call: ast.Call) -> str | None:
    """A call's last name: `f` of `f(..)` or of `x.f(..)`."""
    return _last_name(call.func)


def _called(node: ast.AST) -> set[str]:
    """The last name of every call under `node`."""
    return {n for sub in ast.walk(node) if isinstance(sub, ast.Call) if (n := _call_name(sub))}


def _functions(tree: ast.Module) -> Iterator[tuple[str | None, _Fn]]:
    """(class name or None, function) for every function, methods with their class."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield None, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield node.name, sub


def test_only_the_two_factories_build_an_httpx_client() -> None:
    found = {
        name: sites
        for name, tree in _modules()
        if name not in _FACTORIES and (sites := _client_sites(tree))
    }
    assert found == {}, (
        "send through a client built by server.clients._http.new_client (or server.core."
        "hosts.egress_client in server/core), never httpx.get and the like, so the egress "
        "check runs first"
    )


def _sni_values(node: ast.AST) -> list[ast.expr]:
    """Each value `node` sets the `sni_hostname` extension to."""
    out: list[ast.expr] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Dict):
            out += [v for k, v in zip(sub.keys, sub.values, strict=True) if _is_sni(k)]
        elif isinstance(sub, ast.Assign) and any(
            isinstance(t, ast.Subscript) and _is_sni(t.slice) for t in sub.targets
        ):
            out.append(sub.value)
        elif isinstance(sub, ast.keyword) and sub.arg == "sni_hostname":
            out.append(sub.value)
    return out


def _is_sni(e: ast.AST | None) -> bool:
    return isinstance(e, ast.Constant) and e.value == "sni_hostname"


def _sets_sni(node: ast.AST) -> bool:
    """Whether `node` sets the `sni_hostname` extension: a dict key, an item assignment or
    a keyword of that name."""
    return bool(_sni_values(node))


def _pin_host_of(e: ast.expr) -> str | None:
    """`X` when `e` reads `X.pin.host`."""
    if (
        isinstance(e, ast.Attribute)
        and e.attr == "host"
        and isinstance(e.value, ast.Attribute)
        and e.value.attr == "pin"
        and isinstance(e.value.value, ast.Name)
    ):
        return e.value.value.id
    return None


def _reads_attr(node: ast.AST, name: str, attr: str) -> bool:
    """Whether `node` reads `<name>.<attr>`."""
    return any(
        isinstance(sub, ast.Attribute) and sub.attr == attr and _is_name(sub.value, name)
        for sub in ast.walk(node)
    )


def _params(fn: _Fn, cls: str) -> list[str]:
    """The parameters of `fn` annotated `cls`."""
    a = fn.args
    return [
        p.arg
        for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)
        if p.annotation is not None and _is_name(p.annotation, cls)
    ]


def _starts_with(e: ast.expr, name: str, attr: str) -> bool:
    """Whether `e` begins with `<name>.<attr>`: that attribute itself, a `+` whose leftmost
    operand begins with it, or an f-string whose first part is it."""
    if isinstance(e, ast.Attribute):
        return e.attr == attr and _is_name(e.value, name)
    if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
        return _starts_with(e.left, name, attr)
    if isinstance(e, ast.JoinedStr) and e.values:
        first = e.values[0]
        return (
            isinstance(first, ast.FormattedValue)
            and first.conversion == -1
            and first.format_spec is None
            and _starts_with(first.value, name, attr)
        )
    return False


def _live_sni_faults(tree: ast.Module, rule: _LiveRule) -> list[str]:
    """Each place in a live engine that sets `sni_hostname` other than as
    `extensions={"sni_hostname": X.pin.host}` on one of a client's sending methods
    (`client.stream(..)` and the others in `_HELPERS`) whose URL argument begins with
    `X.base`, in a function that takes `X` as a parameter annotated with the target class
    and binds it nowhere else, so a pinned send goes to a target's pinned address."""
    target_class = rule.target_class
    sound = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        targets = {n for n in _params(fn, target_class) if _bindings(fn, n) == 1}
        if not targets:
            continue
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                continue
            sender = call.func.attr
            if sender not in _HELPERS:
                continue
            url = _arg(call, 1 if sender in _METHOD_FIRST else 0, "url")
            for kw in call.keywords:
                if kw.arg != "extensions" or not isinstance(kw.value, ast.Dict):
                    continue
                for k, v in zip(kw.value.keys, kw.value.values, strict=True):
                    target = _pin_host_of(v) if _is_sni(k) else None
                    if target in targets and url is not None and _starts_with(url, target, "base"):
                        sound.add(id(v))
    return [
        f"line {v.lineno} pins a send other than to the pinned address of a {target_class} "
        "parameter"
        for v in _sni_values(tree)
        if id(v) not in sound
    ]


def test_a_pinned_send_is_made_only_where_its_host_was_vetted() -> None:
    pinning: dict[str, list[str]] = {}
    for name, tree in _modules():
        for cls, fn in _functions(tree):
            if _sets_sni(fn):
                where = f"{cls}.{fn.name}" if cls else fn.name
                if name not in _LIVE_PINNED:
                    assert _called(fn) & _VETTERS, f"{name}::{where} pins an unvetted host"
                pinning.setdefault(name, []).append(where)
        if _sets_sni(tree) and name not in pinning:
            pinning[name] = ["<module>"]
        if name in _LIVE_PINNED:
            assert _live_sni_faults(tree, _LIVE_PINNED[name]) == [], name
    assert set(pinning) == _PINNED | set(_LIVE_PINNED), pinning


def _own_nodes(fn: ast.AST) -> Iterator[ast.AST]:
    """Each node of `fn`'s own scope: a nested function, lambda or class, but not what it
    holds, whose names are its own."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            todo.extend(ast.iter_child_nodes(node))


def _vetted_names(fn: ast.AST) -> dict[str, tuple[str | None, int]]:
    """Each name a live vetter's pin is bound to in `fn`'s own scope (`pin = await
    registrations.pin(..)`, or the last name of `results, pin = await checklist.reach(..)`):
    its refusal test and the line it is bound on."""
    out: dict[str, tuple[str | None, int]] = {}
    for sub in _own_nodes(fn):
        if not (isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Await)):
            continue
        call = sub.value.value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and (call.func.value.id, call.func.attr) in _LIVE_VETTERS
        ):
            continue
        target = sub.targets[0]
        if isinstance(target, ast.Tuple):
            target = target.elts[-1]
        if isinstance(target, ast.Name):
            out[target.id] = (_LIVE_VETTERS[(call.func.value.id, call.func.attr)], sub.lineno)
    return out


def _refuses(test: ast.expr, name: str, attr: str | None) -> bool:
    """Whether an `if` test refuses pin `name`: `<name>.<attr>`, or `<name> is None`."""
    if attr is not None:
        return isinstance(test, ast.Attribute) and test.attr == attr and _is_name(test.value, name)
    return (
        isinstance(test, ast.Compare)
        and _is_name(test.left, name)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _is_name(e: ast.AST, name: str) -> bool:
    return isinstance(e, ast.Name) and e.id == name


def _blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists directly inside `stmt`."""
    out = [getattr(stmt, f, []) for f in ("body", "orelse", "finalbody")]
    out += [h.body for h in getattr(stmt, "handlers", [])]
    out += [c.body for c in getattr(stmt, "cases", [])]
    return out


def _path(block: list[ast.stmt], node: ast.AST) -> list[tuple[list[ast.stmt], int]]:
    """(block, index) from `block` down to the innermost statement list holding `node`."""
    for i, stmt in enumerate(block):
        if any(sub is node for sub in ast.walk(stmt)):
            for inner in _blocks(stmt):
                if deeper := _path(inner, node):
                    return [(block, i), *deeper]
            return [(block, i)]
    return []


def _refused_before(fn: _Fn, call: ast.Call, name: str, attr: str | None, after: int) -> bool:
    """Whether an `if` that refuses pin `name` and ends in a return or raise runs before
    `call` on its way through `fn`'s blocks, after the line the pin is bound on."""
    for block, i in _path(fn.body, call):
        for stmt in block[:i]:
            if (
                isinstance(stmt, ast.If)
                and stmt.lineno > after
                and _refuses(stmt.test, name, attr)
                and isinstance(stmt.body[-1], ast.Return | ast.Raise)
            ):
                return True
    return False


def _binding_sites(node: ast.AST, name: str) -> list[ast.AST]:
    """Each node under `node`, nested scopes included, that binds `name`: an assignment or
    loop target, a parameter, an exception's name, an import, a match capture, a `def` or
    `class`, or a `global` or `nonlocal` declaration, which lets other code rebind it."""
    out: list[ast.AST] = []
    for sub in ast.walk(node):
        bound: str | None = None
        if isinstance(sub, ast.alias):
            bound = sub.asname or sub.name.split(".")[0]
        elif isinstance(sub, ast.Global | ast.Nonlocal):
            bound = name if name in sub.names else None
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            bound = sub.id
        elif isinstance(sub, ast.MatchMapping):
            bound = sub.rest
        elif isinstance(sub, ast.arg):
            bound = sub.arg
        elif isinstance(
            sub,
            ast.ExceptHandler
            | ast.MatchAs
            | ast.MatchStar
            | ast.FunctionDef
            | ast.AsyncFunctionDef
            | ast.ClassDef,
        ):
            bound = sub.name
        if bound == name:
            out.append(sub)
    return out


def _bindings(fn: _Fn, name: str) -> int:
    """How many times `fn`, nested scopes included, binds `name` (`_binding_sites`), the
    function's own name aside."""
    return sum(site is not fn for site in _binding_sites(fn, name))


def _special_attributes(tree: ast.Module) -> list[ast.Attribute]:
    """Each special attribute other than `__name__`, and each `mro`, but `super().__init__`,
    where a class's own `__init__` hands on to its base (a live engine binds no `super`, so
    the name is the builtin's). Special attributes make or change an object (`__setattr__`,
    `__setstate__`) or reach a class, `type` or the module that holds it (`__class__`,
    `__base__`, `__origin__` of `typing.Type`, `__self_class__` of a `super(..)`, `__self__`
    of a builtin function)."""
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and (n.attr == "mro" or (_special(n.attr) and n.attr != "__name__"))
        and not (
            n.attr == "__init__"
            and isinstance(n.value, ast.Call)
            and _is_name(n.value.func, "super")
            and not n.value.args
            and not n.value.keywords
        )
    ]


def _special(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _chain_root(node: ast.expr) -> ast.expr:
    """The expression an attribute or subscript chain starts from."""
    while isinstance(node, ast.Attribute | ast.Subscript):
        node = node.value
    return node


def _live_target_faults(tree: ast.Module, rule: _LiveRule) -> list[str]:
    """In a live engine: each function that builds a target from a pin it did not take from
    a live vetter, takes it again, or builds before refusing it; a target made outside the
    target maker; a builder call outside any function; a pin made, or a pin's host or
    address or a target's pin or base replaced; a class that extends the target class or
    `Pinned`; a call of a call's result (`type(x)(..)`), a type held other than to read its
    `__name__` (a write through it would replace a slot on the class), a special attribute
    or `mro` (`_special_attributes`), or a binding of `super`, whose `__init__` that rule
    lets pass; a builder, the target class, `Pinned`, `replace`, `type` or `typing.Type`
    passed as a value, by name or as an attribute (an attribute named `type` only on a
    chain that starts at an imported name, since a field may be named `type`), or imported
    under another name, which the checks above would not follow; and `builtins` or
    `__builtins__` named or imported."""
    target_class, target_maker, builders = rule.target_class, rule.target_maker, rule.builders
    faults = []
    in_functions = set()
    for _cls, fn in _functions(tree):
        fname = fn.name
        in_functions |= {id(c) for c in ast.walk(fn) if isinstance(c, ast.Call)}
        if fname in builders:
            continue
        vetted = _vetted_names(fn)
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and _call_name(call) in builders):
                continue
            args = [*call.args, *(k.value for k in call.keywords)]
            used = [a.id for a in args if isinstance(a, ast.Name) and a.id in vetted]
            if not used:
                faults.append(f"{fname} builds a pinned target from a pin it did not vet")
            elif any(_bindings(fn, n) > 1 for n in used):
                faults.append(f"{fname} binds its vetted pin's name again")
            elif not any(_refused_before(fn, call, n, *vetted[n]) for n in used):
                faults.append(f"{fname} builds a pinned target before refusing a refused pin")
    in_maker = {
        id(c)
        for _cls, fn in _functions(tree)
        if fn.name == target_maker
        for c in ast.walk(fn)
        if isinstance(c, ast.Call)
    }
    calls = sorted((c for c in ast.walk(tree) if isinstance(c, ast.Call)), key=lambda c: c.lineno)
    name_reads = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr == "__name__" and isinstance(n.ctx, ast.Load)
    }
    call_funcs = {id(c.func) for c in calls}
    for call in calls:
        called = _call_name(call)
        if called == target_class and id(call) not in in_maker:
            faults.append(f"line {call.lineno} makes a target outside {target_maker}")
        elif called in builders and id(call) not in in_functions:
            faults.append(f"line {call.lineno} builds a target outside a function")
        elif called == "Pinned" or (
            called == "replace"
            and any(k.arg in (None, "pin", "base", "host", "address") for k in call.keywords)
        ):
            faults.append(f"line {call.lineno} makes a pin or address no live vetter returned")
        elif isinstance(call.func, ast.Call):
            faults.append(f"line {call.lineno} calls a call's result")
        elif called == "type" and id(call) not in name_reads | call_funcs:
            faults.append(f"line {call.lineno} holds an object's type")
    for special in sorted(_special_attributes(tree), key=lambda n: n.lineno):
        faults.append(
            f"line {special.lineno} uses {special.attr}, which can reach a type or change a target"
        )
    for site in sorted(_binding_sites(tree, "super"), key=lambda n: getattr(n, "lineno", 0)):
        faults.append(f"line {getattr(site, 'lineno', 0)} binds super")
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for b in node.bases:
            base = _last_name(b)
            if base in (target_class, "Pinned"):
                faults.append(f"line {node.lineno} extends {base}")
    typed = _annotation_nodes(tree)
    only_called = {target_class, "Pinned", "replace", "type", "Type", *builders}
    imported = {
        a.asname or a.name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in n.names
    }
    for node in sorted(
        (n for n in ast.walk(tree) if isinstance(n, ast.Name | ast.Attribute)),
        key=lambda n: n.lineno,
    ):
        named = node.id if isinstance(node, ast.Name) else node.attr
        root = _chain_root(node)
        from_import = isinstance(root, ast.Name) and root.id in imported
        if named in _BUILTINS:
            faults.append(f"line {node.lineno} names {named}")
        elif (
            named in only_called
            and isinstance(node.ctx, ast.Load)
            and id(node) not in call_funcs | typed
            and not (named == "type" and isinstance(node, ast.Attribute) and not from_import)
        ):
            faults.append(f"line {node.lineno} passes {named} as a value")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        module = node.module if isinstance(node, ast.ImportFrom) else None
        if any(_BUILTINS & {*(module or "").split("."), *a.name.split(".")} for a in node.names):
            faults.append(f"line {node.lineno} imports builtins")
        if isinstance(node, ast.ImportFrom):
            faults += [
                f"line {node.lineno} imports {a.name} as {a.asname}"
                for a in node.names
                if a.name in only_called and a.asname not in (None, a.name)
            ]
    return faults


def _annotation_nodes(tree: ast.Module) -> set[int]:
    """The ids of the nodes inside an annotation or a class's bases."""
    roots: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            a = node.args
            params = (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
            roots += [p.annotation for p in params if p is not None]
            roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        elif isinstance(node, ast.ClassDef):
            roots += node.bases
    return {id(sub) for root in roots if root is not None for sub in ast.walk(root)}


def _class_named(tree: ast.Module, name: str) -> ast.ClassDef | None:
    """The module-level class `name` when it is the name's one binding (`_binding_sites`), so
    the name holds that class; None when there is no such class, or the module binds the
    name again (another class, an assignment, an import, a class in a block)."""
    sites = _binding_sites(tree, name)
    one = sites[0] if len(sites) == 1 else None
    return one if isinstance(one, ast.ClassDef) and one in tree.body else None


def _bare_fields(cls: ast.ClassDef | None) -> list[str]:
    """Each name dataclass `cls` annotates where every binding of it in the class body is an
    annotation with nothing assigned (a `field(..)` counts as assigned, default or not, and
    so does a walrus in another line): the dataclass takes a field's type from its last
    annotation, but its default from the class attribute any binding may set. Empty without a
    class. A base or pin with nothing assigned is the instance's own however it is
    annotated: as a `ClassVar` the maker's keyword is refused, and as an `InitVar` the
    instance holds none, so its first read raises, where a default would be read instead."""
    if cls is None:
        return []
    bare = {
        id(s.target): s.target.id
        for s in cls.body
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.value is None
    }
    names = dict.fromkeys(bare.values())
    return [n for n in names if all(id(b) in bare for b in _binding_sites(cls, n))]


def _arg(call: ast.Call, index: int, keyword: str) -> ast.expr | None:
    """What `call` passes at position `index` or as `keyword`."""
    if index < len(call.args):
        return call.args[index]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _value_of(fn: _Fn, e: ast.expr) -> ast.expr:
    """`e`, or, when `e` is a name `fn` binds once, by an assignment in its own scope, the
    value assigned."""
    if isinstance(e, ast.Name) and _bindings(fn, e.id) == 1:
        for sub in _own_nodes(fn):
            if isinstance(sub, ast.Assign) and any(_is_name(t, e.id) for t in sub.targets):
                return sub.value
            if isinstance(sub, ast.AnnAssign) and _is_name(sub.target, e.id) and sub.value:
                return sub.value
    return e


def _frozen_with_slots(tree: ast.Module, cls: ast.ClassDef) -> bool:
    """Whether `cls`, in `tree`, is a plain frozen dataclass with slots: decorated by
    `@dataclass(frozen=True, slots=True)` alone, where `dataclass` is bound once, by
    `from dataclasses import dataclass`, and with no base or metaclass that could add a way
    to set a field. No field of an instance can then be set or deleted other than through a
    special method, and it has no `__dict__` to write through."""
    if cls.bases or cls.keywords or len(cls.decorator_list) != 1:
        return False
    d = cls.decorator_list[0]
    if not (
        isinstance(d, ast.Call)
        and isinstance(d.func, ast.Name)
        and d.func.id == "dataclass"
        and not d.args
    ):
        return False
    on = {k.arg for k in d.keywords if isinstance(k.value, ast.Constant) and k.value.value is True}
    imported = [
        a
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "dataclasses" and not stmt.level
        for a in stmt.names
        if a.name == "dataclass" and a.asname is None
    ]
    sites = _binding_sites(tree, "dataclass")
    return {"frozen", "slots"} <= on and len(sites) == 1 and any(sites[0] is a for a in imported)


def _live_builder_faults(tree: ast.Module, rule: _LiveRule) -> list[str]:
    """In a live engine: a target class name bound more than once; a target class whose base
    or pin is missing or has something assigned (`_bare_fields`), that is not a plain frozen
    dataclass with slots (`_frozen_with_slots`), or that holds more than a docstring and its
    fields (a method could make or change a target); each target builder that is missing,
    takes no one `Pinned` pin, binds it again or passes another pin on; and the maker making
    no target, making one other than by `base=` and `pin=` keywords alone (a position would
    depend on the class's fields), or one with another pin or on a base that does not read
    its pin's address."""
    target_class, target_maker, builders = rule.target_class, rule.target_maker, rule.builders
    node = _class_named(tree, target_class)
    shaped = {"base", "pin"} <= set(_bare_fields(node))
    faults = []
    if len(_binding_sites(tree, target_class)) > 1:
        faults.append(f"{target_class} is bound other than by its one class")
    elif not shaped:
        faults.append(f"no class {target_class} holds a base and a pin with nothing assigned")
    if node is not None:
        if not _frozen_with_slots(tree, node):
            faults.append(
                f"line {node.lineno}: class {target_class} is not a frozen dataclass with slots"
            )
        faults += [
            f"line {stmt.lineno}: class {target_class} holds more than its fields"
            for i, stmt in enumerate(node.body)
            if not isinstance(stmt, ast.AnnAssign)
            and not (i == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
        ]
    found = set()
    for _cls, fn in _functions(tree):
        fname = fn.name
        if fname not in builders:
            continue
        found.add(fname)
        pins = _params(fn, "Pinned")
        if len(pins) != 1:
            faults.append(f"{fname} does not take exactly one Pinned parameter")
            continue
        pin = pins[0]
        if _bindings(fn, pin) > 1:
            faults.append(f"{fname} binds its pin again")
        calls = sorted((c for c in ast.walk(fn) if isinstance(c, ast.Call)), key=lambda c: c.lineno)
        for c in calls:
            args = [*c.args, *(k.value for k in c.keywords)]
            if _call_name(c) in builders and not any(_is_name(a, pin) for a in args):
                faults.append(f"line {c.lineno} passes on a pin other than {fname}'s")
        if fname != target_maker:
            continue
        made = [c for c in calls if _call_name(c) == target_class]
        if not made:
            faults.append(f"{fname} makes no {target_class}")
        if not shaped:
            continue
        for c in made:
            if c.args or any(k.arg is None for k in c.keywords):
                faults.append(f"line {c.lineno} makes a target other than by keyword")
                continue
            base = next((k.value for k in c.keywords if k.arg == "base"), None)
            pin_arg = next((k.value for k in c.keywords if k.arg == "pin"), None)
            if pin_arg is None or not _is_name(pin_arg, pin):
                faults.append(f"line {c.lineno} makes a target with a pin other than {fname}'s")
            if base is None or not _reads_attr(_value_of(fn, base), pin, "address"):
                faults.append(f"line {c.lineno} makes a target on a base off its pin's address")
    return faults + [f"no function {b}" for b in sorted(builders - found)]


def _live_vetter_faults(tree: ast.Module) -> list[str]:
    """In a live engine: each live vetter's module name (`registrations`, `checklist`) not
    imported from `_LIVE_VETTER_PACKAGE` at module level, or bound anywhere else (a
    parameter, a local, another import), where a vetter call would reach another object."""
    faults = []
    for local in dict.fromkeys(m for m, _fn in _LIVE_VETTERS):
        imported = {
            id(a)
            for stmt in tree.body
            if isinstance(stmt, ast.ImportFrom)
            and not stmt.level
            and stmt.module == _LIVE_VETTER_PACKAGE
            for a in stmt.names
            if a.name == local and a.asname is None
        }
        if not imported:
            faults.append(f"{local} is not imported from {_LIVE_VETTER_PACKAGE}")
        sites = sorted(_binding_sites(tree, local), key=lambda n: getattr(n, "lineno", 0))
        faults += [
            f"line {getattr(site, 'lineno', 0)} binds {local} other than by its import"
            for site in sites
            if id(site) not in imported
        ]
    return faults


def test_a_live_engine_builds_a_pinned_target_only_where_it_vetted_the_pin() -> None:
    modules = dict(_modules())
    for name, rule in _LIVE_PINNED.items():
        tree = modules[name]
        assert _live_target_faults(tree, rule) == [], name
        assert _live_builder_faults(tree, rule) == [], name
        assert _live_vetter_faults(tree) == [], name
        assert any(
            _call_name(c) in rule.builders
            for _cls, fn in _functions(tree)
            if fn.name not in rule.builders
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
        ), f"{name}: no function builds a pinned target"
    pinned = _class_named(modules[_PINNED_MODULE], "Pinned")
    assert pinned is not None, _PINNED_MODULE
    assert _frozen_with_slots(modules[_PINNED_MODULE], pinned), _PINNED_MODULE


def test_no_other_module_reaches_into_a_live_engine() -> None:
    for name in _LIVE_PINNED:
        dotted = name.removesuffix(".py").replace("/", ".")
        reexports = _reexports(_modules(), dotted)
        reach = [
            f
            for other, t in _modules()
            if other != name
            for f in _private_reach(other, t, dotted, reexports)
        ]
        assert reach == [], reach


def _imported_from(name: str, node: ast.ImportFrom) -> str:
    """The absolute module `node` imports from, in the module file `name`."""
    if not node.level:
        return node.module or ""
    package = name.removesuffix(".py").split("/")[: -node.level]
    return ".".join([*package, *([node.module] if node.module else [])])


def _is_private(attr: str) -> bool:
    return attr.startswith("_") and not _special(attr)


def _named_paths(
    name: str, node: ast.Import | ast.ImportFrom, reexports: Mapping[str, set[str]]
) -> list[tuple[str, str]]:
    """(name bound, dotted path it may name) for each name `node` binds in the module file
    `name`; a bare `import a.b` binds `a`, and a name another module re-exports names each
    path it was bound to there."""
    if isinstance(node, ast.ImportFrom):
        source = _imported_from(name, node)
        return [
            (a.asname or a.name, path)
            for a in node.names
            if a.name != "*"
            for path in reexports.get(f"{source}.{a.name}", {f"{source}.{a.name}"})
        ]
    out = []
    for a in node.names:
        top = a.name.split(".")[0]
        out.append((a.asname, a.name) if a.asname else (top, top))
    return out


def _module_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements that bind module-level names: `body`, and the blocks of its statements
    other than functions and classes."""
    for stmt in body:
        yield stmt
        if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for block in _blocks(stmt):
                yield from _module_level(block)


def _prefixes(path: str) -> set[str]:
    """`path` and each package above it."""
    parts = path.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def _reaching(module: str, reexports: Mapping[str, set[str]]) -> set[str]:
    """The modules and packages a read can reach `module` through: `module`, the packages
    above it, and each module that re-exports one of these, with its packages."""
    out = _prefixes(module)
    for key in reexports:
        out |= _prefixes(key.rpartition(".")[0])
    return out


def _reexports(modules: Sequence[tuple[str, ast.Module]], module: str) -> dict[str, set[str]]:
    """Each module-level name a module binds to a module or package a read can reach
    `module` through, as `<that module's dotted path>.<name>`, mapped to every such path it
    is bound to (a `try` and its handler may bind the same name); gathered until a pass
    finds no new one, since each re-export adds modules to reach through."""
    found: dict[str, set[str]] = {}
    while True:
        before = {k: set(v) for k, v in found.items()}
        reaching = _reaching(module, found)
        for name, tree in modules:
            dotted = name.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
            for node in _module_level(tree.body):
                if not isinstance(node, ast.Import | ast.ImportFrom):
                    continue
                for text, path in _named_paths(name, node, found):
                    key = f"{dotted}.{text}"
                    # A bare `import server...` binds the top package (text == path), which
                    # every module can name already; a package that imports its own module
                    # (`from . import promql`) binds the path the name already has.
                    if text != path and key != path and path in reaching:
                        found.setdefault(key, set()).add(path)
        if found == before:
            return found


def _resolve(
    expr: ast.expr, local: Mapping[str, set[str]], reexports: Mapping[str, set[str]]
) -> set[str]:
    """The dotted paths a name or attribute chain may name, through this module's imports
    (`local`, every path an import binds the name to, in any scope) and the names other
    modules re-export; empty for anything else."""
    if isinstance(expr, ast.Name):
        return set(local.get(expr.id, ()))
    if isinstance(expr, ast.Attribute):
        paths = (f"{base}.{expr.attr}" for base in _resolve(expr.value, local, reexports))
        return {named for path in paths for named in reexports.get(path, {path})}
    return set()


_ACCESS = {ast.Load: "reads", ast.Store: "writes", ast.Del: "deletes"}


def _private_reach(
    name: str, tree: ast.Module, module: str, reexports: Mapping[str, set[str]]
) -> list[str]:
    """Each line of the module file `name` that reaches into `module`: imports a private
    name from it; reads a private name of it, or writes or deletes any name of it or of a
    module or package that leads to it (a patched `registrations`, a replaced engine),
    through any chain of names that may resolve there (this module's imports, in any scope,
    and the names other modules re-export, `reexports`); or holds a module or package that
    leads to `module` other than to reach a name in it (an assignment, an argument, a dict
    value), which the chains would not follow."""
    local: dict[str, set[str]] = {}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        if isinstance(node, ast.ImportFrom) and _imported_from(name, node) == module:
            found += [
                (node.lineno, f"{name}:{node.lineno} imports {a.name}")
                for a in node.names
                if _is_private(a.name)
            ]
        for text, path in _named_paths(name, node, reexports):
            local.setdefault(text, set()).add(path)
    reaching = _reaching(module, reexports)
    if not any(reaching & paths for paths in local.values()):
        return [f for _line, f in sorted(found)]
    parents = {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name | ast.Attribute):
            continue
        parent = parents.get(id(node))
        if (
            isinstance(node.ctx, ast.Load)
            and _resolve(node, local, reexports) & reaching
            and not (isinstance(parent, ast.Attribute) and parent.value is node)
        ):
            found.append(
                (node.lineno, f"{name}:{node.lineno} holds {ast.unparse(node)} as a value")
            )
        if not isinstance(node, ast.Attribute):
            continue
        under = _resolve(node.value, local, reexports)
        loaded = isinstance(node.ctx, ast.Load)
        if (loaded and _is_private(node.attr) and module in under) or (
            not loaded and under & reaching
        ):
            access = _ACCESS[type(node.ctx)]
            found.append((node.lineno, f"{name}:{node.lineno} {access} {node.attr}"))
    return [f for _line, f in sorted(found)]


# Each way another module could reach into a live engine: a private name imported by name;
# one read through the module or a package above it, imported by name, by dotted path, with
# an alias, relatively, or through names other modules re-export, one or two deep; a private
# name written or deleted, a public one patched, the engine replaced in its package, and
# writes through a re-exporting module and a re-export chain; a read kept when a function
# imports another module under the same name; or a module that leads to the engine held in
# a local, a dict or an argument, whose reads are not followed.
_PLANTED_IMPORTER = """
from server.live.app.engines.promql import _Target, check
from server.live.app.engines import promql as p
import server.live.app.engines.promql
from . import promql
from server.live.app import engines
import server.live.app.engines as e

def send(row, ctx, pin):
    p._send(row, ctx, _Target("", {}, pin))
    server.live.app.engines.promql._target
    promql._row_target
    engines.promql._send
    e.promql._client
    p.__name__
    engine = engines.promql
    engine._send
    {"promql": promql}["promql"]._row_target

from server.live.app.query import engines as q
import server.live.app.query
q.promql._send
server.live.app.query.engines.promql._target
from server.live.app import query as qq
qq.source_handlers.engines.promql._send
helper(qq)
promql._literal = str
del promql._CLIENTS
promql.registrations = fake
engines.promql = fake
qq.engines = fake
q.promql.registrations = fake

def shadow():
    from server.live.domain import promql
    return promql.parse
"""


def test_the_private_reach_check_finds_a_planted_importer() -> None:
    name = "server/live/app/engines/other.py"
    reexports = {
        "server.live.app.query.engines": {"server.live.app.engines"},
        "server.live.app.query.source_handlers": {"server.live.app.sources"},
        "server.live.app.sources.engines": {"server.live.app.engines"},
    }
    planted = ast.parse(_PLANTED_IMPORTER)
    assert _private_reach(name, planted, "server.live.app.engines.promql", reexports) == [
        f"{name}:2 imports _Target",
        f"{name}:10 reads _send",
        f"{name}:11 reads _target",
        f"{name}:12 reads _row_target",
        f"{name}:13 reads _send",
        f"{name}:14 reads _client",
        f"{name}:16 holds engines.promql as a value",
        f"{name}:18 holds promql as a value",
        f"{name}:22 reads _send",
        f"{name}:23 reads _target",
        f"{name}:25 reads _send",
        f"{name}:26 holds qq as a value",
        f"{name}:27 writes _literal",
        f"{name}:28 deletes _CLIENTS",
        f"{name}:29 writes registrations",
        f"{name}:30 writes promql",
        f"{name}:31 writes engines",
        f"{name}:32 writes registrations",
    ]


def test_a_name_another_module_re_exports_is_followed() -> None:
    # d, c and b each re-export a name only a later module binds, which one pass alone does
    # not find; a binds it from the package; e's handler binds a name to a module only a
    # second pass knows re-exports.
    modules = [
        ("server/d.py", ast.parse("from server import c\n")),
        (
            "server/e.py",
            ast.parse(
                "try:\n    from server.live.app import engines\n"
                "except ImportError:\n    from server import a as engines\n"
            ),
        ),
        ("server/c.py", ast.parse("from server.b import e\nimport server.live.app.engines\n")),
        ("server/b/__init__.py", ast.parse("from server.a import engines as e\n")),
        (
            "server/a.py",
            ast.parse(
                "from server.live.app import engines\n"
                "def f():\n    from server.live.app.engines import promql\n"
            ),
        ),
    ]
    assert _reexports(modules, "server.live.app.engines.promql") == {
        "server.a.engines": {"server.live.app.engines"},
        "server.b.e": {"server.live.app.engines"},
        "server.c.e": {"server.live.app.engines"},
        "server.d.c": {"server.c"},
        "server.e.engines": {"server.live.app.engines", "server.a"},
    }


# Each fault the live rule must find: a send pinned to another host, sent to the name
# instead of the pinned address, through a class other than the target's, through a target
# parameter bound again, or through a call whose URL argument does not begin with the
# target's base (a wrapper that also takes the base, the base in a header, in a query or
# after an `or`); a target built from an unvetted pin, behind a test that refuses nothing,
# before its refusal, behind a refusal that goes on, from a pin taken again, shadowed,
# captured by a match or declared global, vetted only in a nested function, made outside its
# maker, or at module level; a pin made, or a target's pin and base swapped, named or
# forwarded; a call of a call's result, a type held, written through or aliased (by name, or
# from an imported module under any name, as `enum` binds builtins as `bltns`), or a special
# attribute that makes or changes a target or reaches a type (`super(object, row)` included,
# as is an argument to `super`, another of its attributes or a method named `super`), or
# `super` bound, though `super().__init__`, a type's name and a field named `type` pass; a
# class extending the target's or `Pinned`; a builder, the target class, `replace` and
# `typing.Type` passed as a value, by name or as an attribute, or `replace` imported under
# another name; and `builtins` or `__builtins__` named or imported.
_PLANTED_ENGINE = """
async def by_header(client, target: _Target):
    await client.get(target.base, extensions={"sni_hostname": target.headers["Host"]})

async def by_name(client, target: _Target, row):
    await client.get(f"https://{row.host}", extensions={"sni_hostname": target.pin.host})

async def unvetted(row, opts):
    return _row_target(row, opts, other_pin(row), "")

async def unrefused(row, opts):
    pin = await registrations.pin(row)
    if not pin.host:
        return None
    detail = pin.refusal
    return _row_target(row, opts, pin, detail)

async def refused_late(c, opts):
    results, pin = await checklist.reach(c)
    target = _target(opts, pin)
    if pin is None:
        return None
    return target

async def rebound(row, opts, other):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    pin = other
    return _row_target(row, opts, pin, "")

async def shadowed(row, opts, other):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    build = lambda pin: _row_target(row, opts, pin, "")
    return build(other)

def made_by_name(row, headers, pin):
    return _Target(f"https://{row.host}", headers, pin)

async def swapped(row, opts, other):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    return replace(_row_target(row, opts, pin, ""), pin=other, base=other.host)

if True:
    TARGET = _row_target(None, None, Pinned("h", "", "", ()), "")

class _Replica:
    base: str
    pin: Pinned

async def send_replica(client, r: _Replica):
    await client.get(r.base, extensions={"sni_hostname": r.pin.host})

def _with(t, **changes):
    return replace(t, **changes)

class _Sub(_Target, Pinned):
    pass

async def partial_build(row, opts, secret):
    pin = await registrations.pin(row)
    make = functools.partial(_row_target, row, opts)
    return make(pin, secret)

def partial_target(row, pin):
    return functools.partial(_Target, f"https://{row.host}", {})(pin)

async def moved(row, opts, other):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    return functools.partial(replace, base=other)(_row_target(row, opts, pin, ""))

def swap(targets):
    return list(map(dataclasses.replace, targets))

from dataclasses import replace as _replace

async def logged(row, opts):
    pin = await registrations.pin(row)
    if pin.refusal:
        log.info("refused")
    return _row_target(row, opts, pin, "")

async def rebinds(client, target: _Target, other):
    target = other
    await client.get(target.base, extensions={"sni_hostname": target.pin.host})

async def wrapped(client, target: _Target, row):
    await _post(client, target.base, f"https://{row.host}", extensions={"sni_hostname": target.pin.host})
    await client.stream("POST", f"https://{row.host}", headers={"X": target.base}, extensions={"sni_hostname": target.pin.host})
    await client.stream("POST", f"https://{row.host}/?u={target.base}", extensions={"sni_hostname": target.pin.host})
    await client.get(opts.url or target.base, extensions={"sni_hostname": target.pin.host})

async def matched(row, opts, data):
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    match data:
        case {"pin": pin}:
            pass
    return _row_target(row, opts, pin, "")

async def declared(row, opts):
    global pin
    pin = await registrations.pin(row)
    if pin.refusal:
        return None
    return _row_target(row, opts, pin, "")

def remade(target: _Target, other):
    return type(target)(other, target.headers, target.pin)

def retyped(target: _Target, other):
    cls = type(target)
    object.__setattr__(target, "pin", other)
    target.__setstate__([other, {}, other])
    type(target).base = other
    builtins.type(target).base = other
    t = type
    return cls, target.__class__, type(other).__name__, super().__init__()

async def nested_vet(row, opts):
    async def vet():
        pin = await registrations.pin(row)
        if pin.refusal:
            return None
    return _row_target(row, opts, pin, "")

def aliased_type(row):
    import builtins as b
    return inspect.builtins.type, __builtins__, typing.Type.__origin__(row), row.type

def reflected(row):
    import base64, enum
    from enum import bltns
    return bltns.type, base64.re.enum.bltns.type, enum.EnumType.__base__, len.__self__
    return enum.EnumType.mro(), object.__subclasses__(), row.spec.type, row.type.name
    return super(object, row).__self_class__, super().__setattr__, super().__init__
    return super(object, row).__init__, x.super().__init__, super(t=row).__init__

def super_rebound(t: _Target, host):
    def super():
        return t
    super().__init__(base=host, headers=t.headers, pin=t.pin)
    t.__init__(base=host, headers=t.headers, pin=t.pin)
"""


def test_the_live_rule_finds_a_planted_engine_s_faults() -> None:
    planted = ast.parse(_PLANTED_ENGINE)
    rule = _LIVE_PINNED["server/live/app/engines/promql.py"]
    assert _live_sni_faults(planted, rule) == [
        f"line {n} pins a send other than to the pinned address of a _Target parameter"
        for n in (3, 6, 56, 91, 94, 95, 96, 97)
    ]
    assert _live_target_faults(planted, rule) == [
        "unvetted builds a pinned target from a pin it did not vet",
        "unrefused builds a pinned target before refusing a refused pin",
        "refused_late builds a pinned target before refusing a refused pin",
        "rebound binds its vetted pin's name again",
        "shadowed binds its vetted pin's name again",
        "logged builds a pinned target before refusing a refused pin",
        "matched binds its vetted pin's name again",
        "declared binds its vetted pin's name again",
        "nested_vet builds a pinned target from a pin it did not vet",
        "line 40 makes a target outside _target",
        "line 46 makes a pin or address no live vetter returned",
        "line 49 builds a target outside a function",
        "line 49 makes a pin or address no live vetter returned",
        "line 59 makes a pin or address no live vetter returned",
        "line 70 calls a call's result",
        "line 76 calls a call's result",
        "line 116 calls a call's result",
        "line 119 holds an object's type",
        "line 122 holds an object's type",
        "line 123 holds an object's type",
        "line 120 uses __setattr__, which can reach a type or change a target",
        "line 121 uses __setstate__, which can reach a type or change a target",
        "line 125 uses __class__, which can reach a type or change a target",
        "line 136 uses __origin__, which can reach a type or change a target",
        "line 141 uses __base__, which can reach a type or change a target",
        "line 141 uses __self__, which can reach a type or change a target",
        "line 142 uses mro, which can reach a type or change a target",
        "line 142 uses __subclasses__, which can reach a type or change a target",
        "line 143 uses __self_class__, which can reach a type or change a target",
        "line 143 uses __setattr__, which can reach a type or change a target",
        "line 144 uses __init__, which can reach a type or change a target",
        "line 144 uses __init__, which can reach a type or change a target",
        "line 144 uses __init__, which can reach a type or change a target",
        "line 150 uses __init__, which can reach a type or change a target",
        "line 147 binds super",
        "line 61 extends _Target",
        "line 61 extends Pinned",
        "line 66 passes _row_target as a value",
        "line 70 passes _Target as a value",
        "line 76 passes replace as a value",
        "line 79 passes replace as a value",
        "line 123 names builtins",
        "line 124 passes type as a value",
        "line 136 names __builtins__",
        "line 136 names builtins",
        "line 136 passes Type as a value",
        "line 141 passes type as a value",
        "line 141 passes type as a value",
        "line 81 imports replace as _replace",
        "line 135 imports builtins",
    ]


# Each fault the builder rule must find: a target made with another pin, by position,
# through `**`, or on a base built on the pin's host; a pin replaced on its way to the
# maker; a renamed target class; a pin taken again; a target class that is not a frozen
# dataclass with slots, holds more than its docstring and fields, or gives its base or pin
# a default; and a builder that takes no pin, or is missing.
_PLANTED_BUILDERS = """
from dataclasses import dataclass
@dataclass(frozen=True, slots=True)
class _Target:
    base: str
    headers: dict
    pin: Pinned

def _target(opts, pin: Pinned, *, port):
    host = pin.host
    base = f"https://{host}:{port}"
    if opts.failover:
        return _Target(base=f"https://{pin.address}", headers={}, pin=opts.pin)
    if opts.legacy:
        return _Target(f"https://{pin.address}", {}, pin)
    if opts.extra:
        return _Target(base=f"https://{pin.address}", pin=pin, **opts.extra)
    return _Target(base=base, headers={}, pin=pin)

def _row_target(row, opts, pin: Pinned, address):
    return _target(opts, replace(pin, address=address), port=row.port)
"""
# A target class whose pin and base have defaults: a pin the class supplies when a maker
# passes none, and a base under an aliased `InitVar`, whose default the class keeps while
# no instance holds one. With its first line made `base: str`, the base is annotated twice,
# and the dataclass reads the second; with the default on a first `base: str` and the
# `InitVar` after it, or set by a walrus in the headers' `field(..)`, the class keeps that
# default all the same.
_PLANTED_DEFAULTS = """
from dataclasses import dataclass, InitVar as Init
@dataclass(frozen=True, slots=True)
class _Target:
    headers: dict
    pin: Pinned = NO_PIN
    base: Init[str] = "https://elsewhere.example"
"""
# A maker whose base is assigned only in a nested function, so the name it passes is not
# that one.
_PLANTED_NESTED = """
from dataclasses import dataclass
@dataclass(frozen=True, slots=True)
class _Target:
    base: str
    pin: Pinned

def _target(opts, pin: Pinned):
    def _unused():
        base = f"https://{pin.address}"
    return _Target(base=base, pin=pin)

def _row_target(row, opts, pin: Pinned):
    return _target(opts, pin)
"""
_PLANTED_RENAMED = """
class _Endpoint:
    base: str
    pin: Pinned

def _target(opts, pin: Pinned):
    if not pin.address:
        pin = opts.fallback
    return _Endpoint(opts.base, pin)

def _row_target(row, pin):
    return _target(row.opts, pin)
"""
_PLANTED_METHOD = """
@dataclass(frozen=True)
class _Target:
    \"\"\"A target.\"\"\"

    base: str
    pin: Pinned
    retries = 3

    def moved(self, other):
        return type(self)(other, self.pin)
"""
# Each fault the vetter rule must find: a vetter's module bound again as a parameter, and
# one imported from another package.
_PLANTED_VETTERS = """
from server.live.app import registrations
from server.live import checklist

def run(row, registrations):
    return registrations.pin(row)
"""


def test_the_builder_rule_finds_planted_builders_faults() -> None:
    rule = _LIVE_PINNED["server/live/app/engines/promql.py"]
    planted = ast.parse(_PLANTED_BUILDERS)
    assert _live_builder_faults(planted, rule) == [
        "line 13 makes a target with a pin other than _target's",
        "line 15 makes a target other than by keyword",
        "line 17 makes a target other than by keyword",
        "line 18 makes a target on a base off its pin's address",
        "line 21 passes on a pin other than _row_target's",
    ]
    assert _live_target_faults(planted, rule) == [
        "line 21 makes a pin or address no live vetter returned"
    ]
    assert _live_builder_faults(ast.parse(_PLANTED_RENAMED), rule) == [
        "no class _Target holds a base and a pin with nothing assigned",
        "_target binds its pin again",
        "_target makes no _Target",
        "_row_target does not take exactly one Pinned parameter",
    ]
    assert _live_builder_faults(ast.parse(""), rule) == [
        "no class _Target holds a base and a pin with nothing assigned",
        "no function _row_target",
        "no function _target",
    ]
    method = ast.parse(_PLANTED_METHOD)
    assert _live_builder_faults(method, rule) == [
        "line 3: class _Target is not a frozen dataclass with slots",
        "line 8: class _Target holds more than its fields",
        "line 10: class _Target holds more than its fields",
        "no function _row_target",
        "no function _target",
    ]
    assert _live_target_faults(method, rule) == ["line 11 calls a call's result"]
    assert _live_builder_faults(ast.parse(_PLANTED_BUILDERS + "_Target = _Loose\n"), rule) == [
        "_Target is bound other than by its one class",
        "line 21 passes on a pin other than _row_target's",
    ]
    defaults = ast.parse(_PLANTED_DEFAULTS)
    assert _bare_fields(_class_named(defaults, "_Target")) == ["headers"]
    reannotated = ast.parse(_PLANTED_DEFAULTS.replace("    headers: dict\n", "    base: str\n"))
    assert _bare_fields(_class_named(reannotated, "_Target")) == []
    default_first = _PLANTED_DEFAULTS.replace(
        '    base: Init[str] = "https://elsewhere.example"\n',
        '    base: str = "https://elsewhere.example"\n    base: Init[str]\n',
    )
    assert _bare_fields(_class_named(ast.parse(default_first), "_Target")) == ["headers"]
    walrus = _PLANTED_DEFAULTS.replace(
        "    headers: dict\n", '    headers: dict = field(metadata={"": (base := "x")})\n'
    ).replace('    base: Init[str] = "https://elsewhere.example"\n', "    base: Init[str]\n")
    assert _bare_fields(_class_named(ast.parse(walrus), "_Target")) == []
    assert _live_builder_faults(defaults, rule) == [
        "no class _Target holds a base and a pin with nothing assigned",
        "no function _row_target",
        "no function _target",
    ]
    assert _live_builder_faults(ast.parse(_PLANTED_NESTED), rule) == [
        "line 11 makes a target on a base off its pin's address"
    ]


# One binding of `pin` on each line that names it, in each form `_binding_sites` counts,
# then a line that reads it and writes an attribute of it, which binds nothing.
_PLANTED_BINDINGS = """
pin = 1
for pin in ():
    pass
def f(pin):
    def pin(): pass
    class pin: pass
    nonlocal pin
    global pin
    try: pass
    except E as pin: pass
    match x:
        case [*pin]: pass
        case {**pin}: pass
        case P(pin): pass
    import pin
    from m import a as pin
    with c as pin: pass
    (pin := 2)
    lambda pin: 0
    import pin.sub
    pin.x, other = pin, pin
"""


def test_binding_sites_counts_each_form_it_reads() -> None:
    sites = _binding_sites(ast.parse(_PLANTED_BINDINGS), "pin")
    assert sorted(getattr(n, "lineno", 0) for n in sites) == [
        2, 3, 5, 6, 7, 8, 9, 11, 13, 14, 15, 16, 17, 18, 19, 20, 21
    ]  # fmt: skip


# The plain frozen class `_frozen_with_slots` accepts, then each it or `_class_named` must
# refuse: under another decorator, with a `dataclass` imported from elsewhere, spelled
# through its module or bound again, given a class to process (which makes the decorator
# that class), frozen without slots, with a base, with a metaclass, and a class whose name
# is bound again, by a second class, an assignment or a class in a block.
_IMPORT = "from dataclasses import dataclass\n"
_FROZEN = "@dataclass(frozen=True, slots=True)\n"
_CLASS = "class C:\n    x: int\n"
_FROZEN_CASES = [
    (_IMPORT + _FROZEN + _CLASS, True),
    (_IMPORT + "@wrap\n" + _FROZEN + _CLASS, False),
    ("from attrs import dataclass\n" + _FROZEN + _CLASS, False),
    ("import dataclasses\n@dataclasses.dataclass(frozen=True, slots=True)\n" + _CLASS, False),
    (_IMPORT + "dataclass = wrap(dataclass)\n" + _FROZEN + _CLASS, False),
    (_IMPORT + "@dataclass(M, frozen=True, slots=True)\n" + _CLASS, False),
    (_IMPORT + "@dataclass(frozen=True)\n" + _CLASS, False),
    (_IMPORT + _FROZEN + "class C(Mixin):\n    x: int\n", False),
    (_IMPORT + _FROZEN + "class C(metaclass=M):\n    x: int\n", False),
    (_IMPORT + _FROZEN + _CLASS + _CLASS, False),
    (_IMPORT + _FROZEN + _CLASS + "C = Loose\n", False),
    (_IMPORT + _FROZEN + _CLASS + "if not TYPE_CHECKING:\n    class C:\n        x: int\n", False),
]


def test_the_frozen_check_accepts_only_the_plain_frozen_class() -> None:
    for source, frozen in _FROZEN_CASES:
        tree = ast.parse(source)
        cls = _class_named(tree, "C")
        assert (cls is not None and _frozen_with_slots(tree, cls)) is frozen, source


def test_the_vetter_rule_finds_planted_vetter_faults() -> None:
    assert _live_vetter_faults(ast.parse(_PLANTED_VETTERS)) == [
        "line 5 binds registrations other than by its import",
        "checklist is not imported from server.live.app",
        "line 3 binds checklist other than by its import",
    ]


def _boto_opens(tree: ast.Module) -> list[ast.Call]:
    """Each `<session or boto3>.client("<service>", ...)` call."""
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "client"
        and n.args
        and isinstance(n.args[0], ast.Constant)
        and isinstance(n.args[0].value, str)
    ]


def _guarded(tree: ast.Module) -> set[ast.AST]:
    """The calls passed straight to `guard_boto_client`."""
    return {
        n.args[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and _call_name(n) == "guard_boto_client" and n.args
    }


def test_every_boto3_client_is_guarded() -> None:
    opening: set[str] = set()
    for name, tree in _modules():
        if not any(
            isinstance(n, ast.Import | ast.ImportFrom)
            and any(a.name.startswith("boto3") for a in n.names)
            or isinstance(n, ast.ImportFrom)
            and (n.module or "").startswith("boto3")
            for n in ast.walk(tree)
        ):
            continue
        opens = _boto_opens(tree)
        if not opens:
            continue
        opening.add(name)
        if name in _BOTO_CREDENTIALS_ONLY:
            continue
        guarded = _guarded(tree)
        unguarded = [n.lineno for n in opens if n not in guarded]
        assert not unguarded, f"{name}:{unguarded} opens a boto3 client without guard_boto_client"
    assert opening == _BOTO_GUARDED | _BOTO_CREDENTIALS_ONLY


def test_the_senders_of_other_libraries_check_before_they_send() -> None:
    trees = dict(_modules())
    for name, (cls, fn_name) in _OTHER_SENDERS.items():
        fns = [fn for c, fn in _functions(trees[name]) if c == cls and fn.name == fn_name]
        assert fns, f"{name} has no {fn_name}"
        assert "egress_check" in _called(fns[0]), f"{name}::{fn_name} sends unchecked"


def test_the_scan_finds_a_planted_client_and_an_unvetted_pin() -> None:
    planted = ast.parse(
        "import httpx as h\nfrom httpx import Client, post as send\nc = h.AsyncClient()\n"
        "class S(Client): pass\nh.get('u')\nwith h.stream('GET', 'u'): pass\nsend('u')\n"
        "h.Response(200)\n"
    )
    assert _client_sites(planted) == [3, 4, 5, 6, 7]
    fn = ast.parse("async def send(c):\n    await c.get('u', extensions={'sni_hostname': 'x'})\n")
    (_, node), *_ = _functions(fn)
    assert _sets_sni(node) and not _called(node) & _VETTERS
