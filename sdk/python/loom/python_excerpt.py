"""Select Python source lines from a host's own checkout, without I/O."""

from __future__ import annotations

import ast
import io
import keyword
import re
import sys
import tokenize
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from loom.file_selection import repository_path

_TOTAL = 42
_PER_FILE = 32
_WIDTH = 220
_SOURCE_BYTES = 256 * 1024
_NAME = r"[A-Za-z_]\w*"
_RENDER = re.compile(r"\b(?:display|render|print)(?:s|ed|ing)?\b", re.I)
_EXCLUDE_RENDER = re.compile(
    r"(?:\b(?:no|not|never|avoid|without|leave|leaving|preserve|retain)\b|n['’]t\b)[^.!?]*"
    + _RENDER.pattern
    + "|"
    + _RENDER.pattern
    + r"[^.!?]*\b(?:unchanged|intact|alone)\b",
    re.I,
)
_COMMON = frozenset(
    "and for the from with only when that this any are not other still than will should must "
    "make keep use self return can def else but".split()
)
_Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class ExcerptLine:
    """One original line without its line ending. Numbers start at one.

    An import has no method. The editable flag marks possible implementation
    lines. The host decides what it has permission to change.
    """

    path: str
    number: int
    text: str
    method: str | None
    editable: bool


@dataclass(frozen=True, slots=True)
class PythonExcerpt:
    """Source identities in display order and a compact rendering for inspection."""

    lines: tuple[ExcerptLine, ...]
    context: str


def _split_case(text: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text).lower()


def _singular(word: str) -> str:
    return word.removesuffix("es" if word.endswith(("sses", "ches", "shes", "xes", "zes")) else "s")


def _tokens(text: str) -> set[str]:
    # Keep both spellings so a verb in prose can match a name like readLines.
    result = set()
    for word in re.findall(r"[a-z]{3,}", _split_case(text)):
        word = _singular(word)
        if len(word) < 3 or word in _COMMON:
            continue
        result.add(word)
        for suffix in ("ing", "ed"):
            if word.endswith(suffix) and len(word) >= len(suffix) + 3:
                result.add(word.removesuffix(suffix))
    return result


def _phrases(text: str) -> set[tuple[str, str]]:
    # Punctuation and common words break a phrase. A space in the question
    # can stand for an underscore in an identifier.
    previous = ""
    result = set()
    for token in re.findall(r"[a-z]+|[^\sa-z_-]", _split_case(text)):
        word = _singular(token)
        if len(word) < 3 or word in _COMMON:
            previous = ""
            continue
        if previous:
            result.add((previous, word))
        previous = word
    return result


@dataclass(slots=True)
class _Question:
    words: set[str]
    names: set[str]
    qualified: set[tuple[str, str]]
    explicit: set[str]
    specific: set[str]
    phrases: set[tuple[str, str]]
    labels: set[str]
    calls: set[str]
    actions: set[str]
    attributes: set[str]
    literal_labels: set[str]
    compact: bool
    repeated: set[str]
    rendering: bool


def _question(query: str, *, compact: bool) -> _Question:
    if type(query) is not str or len(query) > 4096 or not query.strip():
        raise ValueError("Expected a nonempty question of at most 4096 characters")
    query = query.replace("::", ".")
    # A minus sign can precede a call or attribute. Resolve that syntax
    # before removing label components from the standalone names.
    qualified = set(re.findall(rf"(?=\b({_NAME})\.({_NAME})\b)", query))
    invoked = set(re.findall(rf"\b({_NAME})\s*\(", query))
    marked = {name for _, name in re.findall(rf"([\"'`])({_NAME})\1", query)}
    standalone = re.sub(r"\b\w+(?:-\w+)+\b", "-", query)
    names = set(re.findall(rf"\b{_NAME}\b", standalone)) | invoked | marked
    names.update(part for pair in qualified for part in pair)
    prose = not qualified and not invoked and all("_" not in name for name in names)
    counts = Counter(re.findall(r"(?<!\S)[a-z]+(?=\s|[.,!?]|$)", query.lower()))
    repeated: set[str] = set()
    if compact:
        frequency = Counter(word for name in re.findall(r"\w+", query) for word in _tokens(name))
        repeated = {word for word, count in frequency.items() if count > 1}
    # Short labels like X-Id can protect a line even when none of their
    # words identify a method.
    literal_labels = set(re.findall(r"\b[a-z][a-z0-9]*(?:-[a-z][a-z0-9]*)+\b", query.lower()))
    labels = {label for label in literal_labels if prose and _tokens(label)}
    # A compound like "hex-encoded" can name a call to hexencode.
    calls = {label.replace("-", "") for label in labels}
    for word in tuple(calls):
        if word.endswith("ed"):
            calls.update((word[:-1], word[:-2]))
    # A display mentioned as a constraint can be outside the requested edit.
    rendering = (
        compact
        and prose
        and not (marked or literal_labels or any(name.isupper() for name in names - {"I"}))
        and (
            "I" not in names or re.search(r"\b(?:do|can|should|would) I\b", query, re.I) is not None
        )
        and bool(_RENDER.search(query))
        and not _EXCLUDE_RENDER.search(query)
    )
    return _Question(
        rendering=rendering,
        words=_tokens(query),
        names=names,
        qualified=qualified,
        explicit=invoked | marked,
        specific=marked | {name for name in names if "_" in name or name.isupper()},
        phrases=_phrases(query) if prose else set(),
        labels=labels,
        calls=calls,
        attributes={leaf for _, leaf in qualified},
        literal_labels=literal_labels,
        compact=compact,
        repeated=repeated,
        actions={word for word, count in counts.items() if count > 1} if prose else set(),
    )


def _parse(source: str) -> tuple[ast.Module, dict[int, int]]:
    # A short file can still contain a deeply nested expression. Limit the
    # work before handing a logical line to the recursive Python parser.
    try:
        width = start = 0
        continuations: dict[int, int] = {}
        for count, token in enumerate(tokenize.generate_tokens(io.StringIO(source).readline), 1):
            if token.type == tokenize.NEWLINE:
                width = 0
            elif token.type not in (tokenize.COMMENT, tokenize.NL):
                # A parenthesized decorator's AST can start on the line
                # after its @. The indexed chunk starts at the @ itself.
                if not width:
                    start = token.start[0]
                elif token.start[0] != start:
                    continuations[token.start[0]] = start
                width += 1
            if width > 1024 or count > 65_536:
                raise ValueError("Python source exceeds the token limit")
        return ast.parse(source), continuations
    except (SyntaxError, tokenize.TokenError, RecursionError, OverflowError) as exc:
        raise ValueError("Cannot parse Python source") from exc


@dataclass(slots=True)
class _File:
    path: str
    lines: list[str]
    hits: list[tuple[int, int]]
    tree: ast.Module
    import_line: int | None
    imports: list[ast.Import | ast.ImportFrom]


def _visible(line: str) -> bool:
    return (
        len(line) <= _WIDTH
        and bool(line.strip())
        and not line.lstrip().startswith("#")
        and line.replace("\t", "").isprintable()
    )


def _bound(alias: ast.alias) -> str:
    return alias.asname or alias.name.partition(".")[0]


def _imports(
    tree: ast.Module, lines: list[str], *, rendering: bool
) -> tuple[int | None, list[ast.Import | ast.ImportFrom]]:
    # Keep one import for orientation, preferring the standard library.
    last = standard = None
    imports: list[ast.Import | ast.ImportFrom] = []
    for node in tree.body:
        if isinstance(node, (_Function, ast.ClassDef)):
            break
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or node.lineno != node.end_lineno:
            continue
        line = lines[node.lineno]
        if not _visible(line) or ";" in line:
            continue
        if rendering:
            imports.append(node)
        last = node.lineno
        name = node.names[0].name if isinstance(node, ast.Import) else node.module
        if name and name.partition(".")[0] in sys.stdlib_module_names:
            standard = last
    if imports:
        # An ineligible import can still rebind the name on a visible line.
        bindings = Counter(
            _bound(alias)
            for stmt in tree.body
            if isinstance(stmt, (ast.Import, ast.ImportFrom))
            for alias in stmt.names
        )
        imports = [node for node in imports if all(bindings[_bound(a)] == 1 for a in node.names)]
    return standard or last, imports


def _nodes(fn: _Function) -> Iterator[ast.AST]:
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (_Function, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _calls(fn: _Function, owner: str) -> dict[tuple[str, str], list[ast.Call]]:
    calls: dict[tuple[str, str], list[ast.Call]] = defaultdict(list)
    for node in _nodes(fn):
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name):
                calls["", target.id].append(node)
            elif (
                owner
                and isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in ("self", "cls", owner)
            ):
                calls[owner, target.attr].append(node)
    return calls


@dataclass(slots=True, eq=False)
class _Method:
    file: _File
    owner: str
    scope: ast.ClassDef | None
    fn: _Function
    declarations: set[int]
    signature: list[int]
    body: list[int]
    calls: dict[tuple[str, str], list[ast.Call]]
    qualified: bool
    type_query: bool

    @property
    def name(self) -> str:
        return f"{self.owner}.{self.fn.name}" if self.owner else self.fn.name

    @property
    def text(self) -> str:
        return "\n".join(self.file.lines[n] for n in self.signature + self.body)

    @property
    def line_count(self) -> int:
        return len(self.signature) + len(self.body)

    @property
    def protocol(self) -> bool:
        return self.fn.name.startswith("__") and self.fn.name.endswith("__")

    @property
    def short_protocol(self) -> bool:
        return self.protocol and self.line_count <= 6


def _mentioned(method: _Method, query: _Question) -> bool:
    """Look for a code name in a question that names no declaration."""
    action = method.fn.name.strip("_").lower()
    repeated = (
        action in query.actions
        and action in query.words
        and any(method.owner.lower() == name.lower() for name in query.names)
    )
    doc = ast.get_docstring(method.fn, clean=False)
    corroborated = bool(doc and query.phrases and _phrases(doc) & query.phrases)
    if not repeated and not corroborated and not query.labels:
        return False
    visible = set(method.body)
    if query.calls and any(
        name.lower() in query.calls and any(site.lineno in visible for site in sites)
        for (_, name), sites in method.calls.items()
    ):
        return True
    for node in _nodes(method.fn):
        if not isinstance(node, ast.expr) or node.lineno not in visible:
            continue
        if repeated and isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == method.fn.name:
                return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.lower() in query.labels:
                return True
        if corroborated and isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            # A property returning its own backing field just repeats its name.
            if (
                "_" in name
                and name.strip("_") != method.fn.name.strip("_")
                and _phrases(name) & query.phrases
            ):
                return True
    return False


def _score(method: _Method, query: _Question) -> float:
    fn, owner, file = method.fn, method.owner, method.file
    body = method.text
    terms = query.words & _tokens(fn.name)
    specific = query.specific.intersection(re.findall(rf"\b{_NAME}\b", body))
    exact = method.qualified or fn.name in query.explicit or fn.name in query.specific
    start, end = min(method.declarations), fn.end_lineno or fn.lineno
    anchor = max(
        1.5 / rank + 6 * (start <= line <= end) + 3 * (line in method.declarations)
        for rank, line in file.hits
    )
    # An exact spelling outweighs a shared topic. A hit inside the function
    # carries more information than its file's rank alone.
    return (
        22 * method.qualified
        + 12 * exact
        + 6 * (owner in query.names)
        + 4 * len(terms)
        + 2 * len(query.words & _tokens(owner))
        + min(7, len(_tokens(body) & query.words))
        + 5 * min(2, len(specific))
        + ((2 + 5 * bool(terms)) if owner in query.names and method.protocol else 0)
        + anchor
    )


def _methods(
    file: _File, tree: ast.Module, continuations: dict[int, int], query: _Question
) -> list[_Method]:
    omitted: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (_Function, ast.ClassDef))
            and ast.get_docstring(node, clean=False) is not None
        ):
            doc = node.body[0]
            omitted.update(range(doc.lineno, (doc.end_lineno or doc.lineno) + 1))
    methods = []
    # Only direct members. A function-local class would overlap its outer body.
    scopes: list[ast.ClassDef | None] = [None]
    scopes.extend(cls for cls in tree.body if isinstance(cls, ast.ClassDef))
    for scope in scopes:
        owner = scope.name if scope else ""
        members = scope.body if scope else tree.body
        for fn in members:
            if not isinstance(fn, _Function) or not fn.end_lineno or len(owner) > _WIDTH:
                continue
            first = fn.body[0].lineno
            if len(fn.name) > _WIDTH or file.lines[first][: fn.body[0].col_offset].strip():
                continue  # No separate body line.
            visible = [
                n
                for n in range(fn.lineno, fn.end_lineno + 1)
                if n not in omitted and _visible(file.lines[n])
            ]
            signature = [n for n in visible if n < first]
            body = [n for n in visible if n >= first]
            if (
                not body
                or not signature
                or signature[0] != fn.lineno
                or len(signature) >= _PER_FILE
                or any(len(file.lines[n]) > _WIDTH for n in range(fn.lineno, first))
            ):
                continue
            declarations = {continuations.get(d.lineno, d.lineno) for d in fn.decorator_list}
            declarations.add(fn.lineno)
            method = _Method(
                file,
                owner,
                scope,
                fn,
                declarations,
                signature,
                body,
                _calls(fn, owner),
                (owner, fn.name) in query.qualified,
                owner in query.names and all(cls != owner for cls, _ in query.qualified),
            )
            methods.append(method)
    return methods


def _explicit_functions(ranked: list[_Method], query: _Question) -> list[_Method]:
    # A qualified call names its owner. Only a separate call or quoted name
    # can identify a module function alongside that method.
    names = query.explicit - query.attributes
    if not names:
        return []
    matches = [m for m in ranked if m.fn.name in names]
    counts = Counter(m.fn.name for m in matches)
    return [m for m in matches if not m.owner and counts[m.fn.name] == 1]


def _documented_member(method: _Method, query: _Question) -> bool:
    """Corroborate a class described in prose with a visible read or diagnostic."""
    owner = _tokens(method.owner) & query.words
    if not owner:
        return False
    doc = ast.get_docstring(method.fn, clean=False)
    if not doc:
        return False

    # A repeated word must name both the operation and a value it reads.
    described = _tokens(doc)
    terms = (_tokens(method.fn.name) - owner) & query.repeated & described
    if not owner & described:
        terms.clear()
    # An error can name the operation even when the method abbreviates it.
    title = _phrases(method.owner) & query.phrases
    phrases = (_phrases(doc) & query.phrases) - title if title else set()
    if not terms and not phrases:
        return False

    visible = set(method.body)
    for node in _nodes(method.fn):
        if terms and isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if (node.end_lineno or node.lineno) in visible and _singular(name) in terms:
                return True
        if phrases and isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            if any(
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.lineno == arg.end_lineno
                and arg.lineno in visible
                and _phrases(arg.value) & phrases
                for arg in node.exc.args
            ):
                return True
    return False


def _seeds(ranked: list[_Method], query: _Question) -> list[_Method]:
    functions = _explicit_functions(ranked, query)
    qualified = [m for m in ranked if m.qualified]
    if qualified:
        return (qualified + functions)[:2]
    clues = [m for m in ranked if _mentioned(m, query)]
    if not clues:
        if (
            query.compact
            and query.phrases
            and not query.explicit
            and not any(
                m.type_query or m.fn.name in query.names or _identified(m, query)
                for m in ranked[:2]
            )
        ):
            members = [m for m in ranked if _documented_member(m, query)]
            # Keep the usual helper selection when the leading hit calls it.
            # The call site explains the input.
            if len(members) == 1 and not _calls_method(ranked[0], members[0]):
                return members
        return list(dict.fromkeys(functions + ranked[:2]))[:2]

    local = [m for m in clues if m.type_query]
    scope = [m for m in ranked if m.type_query] if local else ranked
    exact = [m for m in scope if m.fn.name in query.names]
    marked = [m for m in exact if m.fn.name in query.specific]
    if local:
        order = marked + exact + local + scope[:2]
    else:
        # Keep a bare verb if it already identifies one of the leading
        # matches unambiguously. It can name methods on unrelated classes.
        owners = [m for m in ranked[:2] if m.type_query]
        unambiguous = exact if len(exact) == 1 and exact[0] in ranked[:2] else []
        order = marked + owners + unambiguous + clues
    return list(dict.fromkeys(functions + order))[:2]


def _terms(method: _Method, query: _Question) -> set[str]:
    return _tokens(method.text) & query.words


def _named_value(node: ast.expr, query: _Question) -> bool:
    # The receiver can have a different name inside a helper.
    if isinstance(node, ast.Attribute):
        return node.attr in query.attributes
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.lower() in query.literal_labels
    )


def _named_lines(method: _Method, query: _Question) -> Iterator[int]:
    # A field inside a lambda is visible evidence even though the outer
    # function does not necessarily execute the lambda's calls.
    if not (query.attributes or query.literal_labels):
        return
    visible = set(method.signature + method.body)
    for node in ast.walk(method.fn):
        if isinstance(node, ast.expr) and _named_value(node, query):
            for number in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                if number in visible:
                    yield number


def _identified(method: _Method, query: _Question) -> bool:
    exact = query.specific | query.explicit
    return (
        method.qualified
        or method.fn.name in exact
        or (method.type_query and method.fn.name in query.names)
        or bool(exact and exact.intersection(re.findall(rf"\b{_NAME}\b", method.text)))
        or _mentioned(method, query)
        or any(_named_lines(method, query))
    )


def _calls_method(first: _Method, other: _Method) -> bool:
    return (other.owner, other.fn.name) in first.calls and (
        not other.owner or first.file is other.file
    )


def _keep_alternative(first: _Method, other: _Method, query: _Question) -> bool:
    # Keep both candidates when they fit. A weak alternative can otherwise
    # crowd out the implementation of the named method.
    if first.line_count + other.line_count <= _PER_FILE:
        return True
    if _identified(other, query) or _calls_method(first, other) or _calls_method(other, first):
        return True
    if other.type_query:
        return True
    if _identified(first, query):
        return False
    main, extra = _terms(first, query), _terms(other, query)
    return bool(extra - main) and len(extra) >= len(main)


def _keep_helper(first: _Method, method: _Method, query: _Question) -> bool:
    if _identified(method, query) or method.fn.name in query.names:
        return True
    end = method.fn.end_lineno or method.fn.lineno
    if any(min(method.declarations) <= n <= end for _, n in method.file.hits):
        return True
    if method.line_count <= 6 or len(first.body) == 1:
        return True
    # A short wrapper can delegate the entire check to a helper whose
    # name says little about the error.
    if len(first.body) <= 5 and _terms(method, query) - _terms(first, query):
        return True
    known = _tokens(first.owner) | _tokens(first.fn.name)
    return bool((_tokens(method.fn.name) & query.words) - known)


def _rebinds_self(fn: _Function) -> bool:
    # A comprehension target named self can make a different object look like the receiver.
    return any(
        isinstance(n, ast.Name) and n.id == "self" and not isinstance(n.ctx, ast.Load)
        for n in _nodes(fn)
    )


def _display_path(ranked: list[_Method], names: set[str]) -> list[_Method]:
    """Find a single string conversion that reads multiple fields from the question."""
    methods = {m.fn: m for m in ranked}
    renderers = {m.scope: m for m in ranked if m.scope and m.fn.name == "__str__"}
    match: list[_Method] = []
    for scope, renderer in renderers.items():
        definitions = Counter(n.name for n in scope.body if isinstance(n, _Function))
        args = renderer.fn.args
        positional = args.posonlyargs + args.args
        if (
            definitions["__str__"] != 1
            or not isinstance(renderer.fn, ast.FunctionDef)
            or renderer.fn.decorator_list
            or len(positional) != 1
            or positional[0].arg != "self"
            or args.kwonlyargs
            or _rebinds_self(renderer.fn)
        ):
            continue
        # A direct call in the returned expression can build the string in parts.
        body = set(renderer.body)
        returns = [
            n
            for n in renderer.fn.body
            if isinstance(n, ast.Return) and n.lineno == n.end_lineno and n.lineno in body
        ]
        if not returns:
            continue
        # A different call on the same line may have an unrelated side effect.
        returned = {c for stmt in returns for c in ast.walk(stmt) if isinstance(c, ast.Call)}
        for fn in scope.body:
            if (
                not isinstance(fn, ast.FunctionDef)
                or fn.decorator_list
                or fn not in methods
                or definitions[fn.name] != 1
            ):
                continue
            method = methods[fn]
            if method is not renderer and not any(
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self"
                and call in returned
                for call in renderer.calls.get((renderer.owner, fn.name), ())
            ):
                continue
            params = fn.args.posonlyargs + fn.args.args
            if not params or params[0].arg != "self" or _rebinds_self(fn):
                continue
            visible = set(method.body)
            targets = {c.func for calls in method.calls.values() for c in calls}
            fields = {
                n.attr
                for n in _nodes(fn)
                if isinstance(n, ast.Attribute)
                and isinstance(n.ctx, ast.Load)
                and isinstance(n.value, ast.Name)
                and n.value.id == "self"
                and n not in targets
                and n.attr.lower() in names
                and n.lineno in visible
                and n.end_lineno in visible
            }
            if len(fields) >= 2:
                if match:
                    return []
                match = [renderer] if method is renderer else [renderer, method]
    return match


def _display_import(path: list[_Method], query: _Question) -> int | None:
    """A phrase such as 'normalized titles' can name an imported helper."""
    file = path[0].file
    usual = file.import_line
    if usual is None or any(hit == usual for _, hit in file.hits):
        return usual
    used = {n.id for m in path for n in ast.walk(m.fn) if isinstance(n, ast.Name)}
    match = None
    for node in file.imports:
        for alias in node.names:
            bound = _bound(alias)
            if node.lineno == usual and bound in used:
                return usual
            if not isinstance(node, ast.ImportFrom):
                continue
            parts = re.fullmatch(r"([a-z]{3,})_([a-z]{3,})", bound)
            if not parts:
                continue
            verb, noun = parts.groups()
            past = verb + ("d" if verb.endswith("e") else "ed")
            if any((word, _singular(noun)) in query.phrases for word in (verb, past)):
                if match is not None:
                    return usual
                match = node.lineno
    return match or usual


def _branch_call(caller: _Method, terms: set[str], names: set[str]) -> tuple[str, str] | None:
    """Match one visible equality guard that directly delegates its entire branch."""
    hit = caller.file.hits[0][1]
    header = hit in caller.declarations or (
        hit == caller.fn.body[0].lineno and ast.get_docstring(caller.fn) is not None
    )
    visible = set(caller.body)
    target = None
    guards: dict[ast.If, str] = {}
    for node in _nodes(caller.fn):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            test = test.values[0]
        if not isinstance(test, ast.Compare) or not isinstance(test.left, ast.Name):
            continue
        key = test.left.id
        short = node.lineno == node.test.end_lineno and node.lineno in visible
        # A membership test can introduce an elif chain on the same key.
        if hit == node.lineno and short and isinstance(test.ops[0], ast.In):
            arm = node
            while len(arm.orelse) == 1 and isinstance(arm.orelse[0], ast.If):
                arm = arm.orelse[0]
                guards[arm] = key
        tag = test.comparators[0]
        if not isinstance(test.ops[0], ast.Eq) or not isinstance(tag, ast.Constant):
            continue
        if not isinstance(tag.value, str) or not tag.value.isalpha():
            continue
        word = _singular(tag.value.lower())
        if word not in terms:
            continue
        if target or not short or len(test.ops) != 1 or not (header or guards.get(node) == key):
            return None
        if any(
            isinstance(n, ast.Name)
            and n.id.lower() in names
            or isinstance(n, ast.Attribute)
            and n.attr.lower() in names
            for n in ast.walk(node.test)
        ):
            return None
        stmt = node.body[0]
        if len(node.body) != 1 or stmt.lineno not in visible or stmt.lineno != stmt.end_lineno:
            return None
        if not isinstance(stmt, (ast.Return, ast.Assign, ast.AnnAssign)):
            return None
        if not isinstance(stmt.value, ast.Call) or not isinstance(stmt.value.func, ast.Name):
            return None
        target = stmt.value.func.id, word
    # A reversed comparison or a membership list can consume the same
    # tag before the apparent destination. Require one literal in this scope.
    if (
        target
        and sum(
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and _singular(n.value.lower()) == target[1]
            for n in _nodes(caller.fn)
        )
        != 1
    ):
        return None
    return target


def _branch_helper(
    caller: _Method, other: _Method, ranked: list[_Method], query: _Question, text: str
) -> _Method | None:
    if caller.owner or len(caller.file.hits) != 1 or caller.file is not other.file:
        return None
    if query.qualified or query.explicit or query.specific - {"A", "I"}:
        return None
    names = {word.lower() for word in query.names}
    if not _calls_method(caller, other):
        return None
    # An exclusion may repeat the field to leave alone. A guard edit
    # needs its caller even when its field and helper are unambiguous.
    if re.search(
        r"\b(?:no|not|never|without|avoid|except|unless|untouched|unchanged|intact)\b"
        r"|n['’]t\b|\b(?:if|elif|else|guards?|conditions?|branch(?:es)?|dispatch(?:er)?|checks?|routing)\b",
        text,
        re.I,
    ):
        return None
    if any(m.fn.name.lower() in names or _identified(m, query) for m in (caller, other)):
        return None
    match = _branch_call(caller, {word for word in query.repeated if len(word) >= 4}, names)
    if not match:
        return None
    name, word = match
    for clause in re.split(r"[.!?;,\n]", text):
        if word in _tokens(clause) and re.search(
            r"\b(?:preserv(?:es?|ed|ing)|keep(?:s|ing)?|kept|leav(?:es?|ing)|left|retain(?:s|ed|ing)?)\b",
            clause,
            re.I,
        ):
            return None
    matches = [m for m in ranked if m.file is caller.file and not m.owner and m.fn.name == name]
    if len(matches) != 1 or matches[0] in (caller, other) or word not in _tokens(name):
        return None
    helper = matches[0]
    fn = helper.fn
    if not isinstance(fn, ast.FunctionDef) or fn.decorator_list or helper.line_count > 8:
        return None
    # A second binding or call can make the handoff ambiguous.
    if len(caller.calls["", name]) != 1 or any(
        (n is not fn and getattr(n, "name", None) == name)
        or (isinstance(n, ast.Name) and n.id == name and not isinstance(n.ctx, ast.Load))
        or (isinstance(n, ast.arg) and n.arg == name)
        or (isinstance(n, ast.alias) and _bound(n) in (name, "*"))
        or (isinstance(n, ast.MatchMapping) and n.rest == name)
        for n in ast.walk(caller.file.tree)
    ):
        return None
    lines = helper.file.lines[fn.lineno : (fn.end_lineno or fn.lineno) + 1]
    if any(
        line.strip() and not _visible(line) for line in lines if not line.lstrip().startswith("#")
    ):
        return None
    if word in _tokens(ast.get_docstring(fn, clean=False) or "") or any(
        isinstance(n, ast.Name) and word in _tokens(n.id) for n in _nodes(fn)
    ):
        return helper
    return None


def _select(ranked: list[_Method], query: _Question) -> list[_Method]:
    selected = _seeds(ranked, query)
    if not selected:
        return []
    first = selected[0]
    if query.compact and len(selected) == 2 and not _keep_alternative(first, selected[1], query):
        selected.pop()
    for method in ranked:
        if method is not first and _calls_method(first, method):
            if method not in selected and (not query.compact or _keep_helper(first, method, query)):
                selected.append(method)
            break
    # Short data model methods on a named type often need to agree.
    for seed in selected.copy():
        if seed.type_query:
            for method in ranked:
                if (
                    method.file is seed.file
                    and method.owner == seed.owner
                    and method.short_protocol
                    and method not in selected
                ):
                    selected.append(method)
                    if len(selected) == _TOTAL // 2:
                        return selected
    named = {word.lower() for word in query.names} if query.rendering else set()
    if query.rendering and not any(
        m.type_query or m.fn.name.lower() in named or any(n in m.body for _, n in m.file.hits)
        for m in selected
    ):
        path = _display_path(ranked, named)
        if (
            path
            and sum(m.line_count for m in path) + int(path[0].file.import_line is not None)
            <= _PER_FILE
            and (
                set(path) == set(selected)
                or not any(m is p or _calls_method(m, p) for m in selected for p in path)
            )
        ):
            path[0].file.import_line = _display_import(path, query)
            return path
    return selected


def _allocate(
    selected: list[_Method], sites: dict[_Method, int]
) -> tuple[dict[_Method, int], dict[str, int]]:
    # An optional import must never displace a signature and its first body line.
    used: Counter[str] = Counter()
    remaining = _TOTAL
    widths: dict[_Method, int] = {}
    for method in selected:
        path = method.file.path
        # A fragment can show only the early return of a short method.
        whole = method.short_protocol and method not in sites
        minimum = len(method.signature) + (len(method.body) if whole else 1)
        if minimum <= min(remaining, _PER_FILE - used[path]):
            widths[method] = minimum
            used[path] += minimum
            remaining -= minimum

    imports: dict[str, int] = {}
    for method in widths:
        path, line = method.file.path, method.file.import_line
        if line is not None and path not in imports and remaining and used[path] < _PER_FILE:
            imports[path] = line
            used[path] += 1
            remaining -= 1

    # Give each body a few lines before spending the rest by rank.
    for cap in (5, _PER_FILE):
        for method, current in widths.items():
            if method in sites or current >= cap:
                continue
            path = method.file.path
            target = min(cap, method.line_count)
            added = min(remaining, _PER_FILE - used[path], target - current)
            widths[method] += added
            used[path] += added
            remaining -= added
    return widths, imports


def _call_site(caller: _Method, shown: dict[_Method, int]) -> int | None:
    # A name match suggests where to look. It cannot resolve a dynamic call.
    calls = [
        node
        for helper in shown
        if helper is not caller
        and not helper.owner
        and any(line in helper.declarations for _, line in helper.file.hits)
        for node in caller.calls.get(("", helper.fn.name), ())
    ]
    if (
        len(calls) == 1
        and calls[0].lineno == calls[0].end_lineno
        and calls[0].lineno in caller.body
    ):
        return calls[0].lineno
    return None


def _window(method: _Method, width: int, words: set[str]) -> list[int]:
    if len(method.body) <= width:
        return method.body
    terms = {n: _tokens(method.file.lines[n]) & words for n in method.body}

    def distance(n: int) -> int:
        return min(abs(n - hit) for _, hit in method.file.hits)

    peak = max(
        method.body,
        key=lambda n: (len(terms[n]), -distance(n), -n),
    )
    # Prefer the lines nearest the strongest match unless another window
    # covers more query terms, for example a guard before the matching call.
    nearest = sorted(sorted(method.body, key=lambda n: (abs(n - peak), n))[:width])
    covered = {word for n in nearest for word in terms[n]}
    if all(matches <= covered for matches in terms.values()):
        return nearest

    def coverage(i: int) -> tuple[int, bool, int, int]:
        window = method.body[i : i + width]
        matched = [terms[n] for n in window]
        return (
            len(set().union(*matched)),
            window[0] == nearest[0],
            sum(map(len, matched)),
            -distance(window[width // 2]),
        )

    start = max(range(len(method.body) - width + 1), key=coverage)
    return method.body[start : start + width]


def _statement_span(
    method: _Method, width: int, ranges: list[tuple[int, int]], lo: int, hi: int
) -> list[int]:
    """Choose an enclosing guard and complete the final statement where possible."""

    def size(first: int, last: int) -> int:
        return bisect_right(method.body, last) - bisect_left(method.body, first)

    begin = min((a for a, b in ranges if a <= lo <= b and size(a, hi) <= width), default=lo)
    # Close a nested branch before extending to the rest of a large compound.
    ends = [b for a, b in ranges if begin < a <= hi <= b and size(begin, b) <= width]
    end = max(ends, default=hi)
    if end == hi:
        end = min((b for a, b in ranges if a <= hi <= b and size(begin, b) <= width), default=hi)
    return [n for n in method.body if begin <= n <= end]


def _linked_window(method: _Method, width: int, needed: set[int]) -> list[int] | None:
    """Reconnect a displayed helper without losing the evidence in the original window."""
    # Whole statements keep the guard and all arguments of a split call.
    retained: set[int] = set()
    for node in method.fn.body:
        start = bisect_left(method.body, node.lineno)
        stop = bisect_right(method.body, node.end_lineno or node.lineno)
        lines = method.body[start:stop]
        if needed.isdisjoint(lines):
            continue
        if len(lines) > width:
            return None
        # The receiver can fit on one line while the method name or an argument is hidden.
        for n in range(node.lineno, (node.end_lineno or node.lineno) + 1):
            text = method.file.lines[n].lstrip()
            if text and not text.startswith("#") and n not in lines:
                return None
        retained.update(lines)
        if len(retained) > width:
            return None
    if not needed.issubset(retained):
        return None
    # Include the setup and final result when they fit.
    first = bisect_left(method.body, min(retained))
    last = bisect_right(method.body, max(retained))
    if len(retained) + first <= width:
        retained.update(method.body[:first])
    if len(retained) + len(method.body) - last <= width:
        retained.update(method.body[last:])
    return sorted(retained)


def _focus(method: _Method, width: int, query: _Question, shown: dict[_Method, int]) -> list[int]:
    window = _window(method, width, query.words)
    if not query.compact or len(window) == len(method.body):
        return window
    keep = {hit for _, hit in method.file.hits}
    local: set[int] = set()
    for helper in shown:
        if _calls_method(method, helper):
            calls = {c.lineno for c in method.calls[helper.owner, helper.fn.name]}
            keep.update(calls)
            if method is not helper and method.file is helper.file and calls.isdisjoint(window):
                local.update(calls)
    narrow = bool(query.repeated) and len(window) > _PER_FILE // 2
    if not local and not narrow:
        return window
    keep.update(_named_lines(method, query))
    exact = query.specific | query.explicit
    keep.update(
        n for n in window if exact.intersection(re.findall(rf"\b{_NAME}\b", method.file.lines[n]))
    )
    focused = _repeated_window(method, window, query, keep) if narrow else window
    if not local:
        return focused
    needed = local | keep.intersection(window)
    needed.update(n for n in window if _tokens(method.file.lines[n]) & query.words)
    if focused != window:
        # Narrowing can restore a guard just beyond the initial window.
        needed.update(focused)
    return _linked_window(method, width, needed) or focused


def _repeated_window(
    method: _Method, window: list[int], query: _Question, keep: set[int]
) -> list[int]:
    width, budget = len(window), _PER_FILE // 2
    # A repeated name in code gives a more precise location than a word
    # in a diagnostic string.
    hits: Counter[int] = Counter()
    results: set[int] = set()
    ranges: list[tuple[int, int]] = []
    for node in _nodes(method.fn):
        if isinstance(node, ast.Return) and node.lineno == node.end_lineno:
            results.add(node.lineno)
        if isinstance(node, (ast.Name, ast.Attribute)):
            identifier = node.id if isinstance(node, ast.Name) else node.attr
            if _tokens(identifier) & query.repeated:
                hits[node.lineno] += 1
        if isinstance(node, ast.stmt) and node.end_lineno:
            ranges.append((node.lineno, node.end_lineno))
            if isinstance(node, ast.If) and node.orelse:
                ranges.append((node.lineno, node.body[-1].end_lineno or node.lineno))
    if not hits:
        return window
    terms = {n: _tokens(method.file.lines[n]) & query.words for n in window}

    def evidence(part: list[int]) -> tuple[int, int, int]:
        return (
            sum(hits[n] for n in part),
            len(set().union(*(terms[n] for n in part))),
            -min(abs(part[budget // 2] - n) for _, n in method.file.hits),
        )

    focus = max((window[i : i + budget] for i in range(len(window) - budget + 1)), key=evidence)
    active = [n for n in focus if hits[n]]
    if len(active) < 2:
        return window
    focused = _statement_span(method, width, ranges, active[0], active[-1])

    # Two mentions of a variable can sit far from the check the question names.
    def strength(n: int) -> int:
        # Count words in identifiers and literals. A keyword such as
        # "raise" cannot make an unrelated exception a stronger match.
        names = re.findall(rf"\b{_NAME}\b", method.file.lines[n])
        text = " ".join(w for w in names if not keyword.iskeyword(w))
        return len(_tokens(text) & query.words)

    peak = max(map(strength, focused), default=0)
    retained = set(focused)
    for n in window:
        if n not in retained and strength(n) > peak:
            retained.update(_statement_span(method, width - len(retained), ranges, n, n))
            if len(retained) > width:
                return window
    if not keep.intersection(window) <= retained:
        return window
    # A result can match as many words as its inputs. Keep a tied return
    # when it fits without displacing a stronger check.
    for n in window:
        if len(retained) < width and n in results and strength(n) == peak > 0:
            retained.update(_statement_span(method, width - len(retained), ranges, n, n))
    return sorted(retained)


def _editable(text: str) -> bool:
    return not text.lstrip().startswith(
        ("@", "def ", "async def ", "class ", "from ", "import ", "#")
    ) and bool(re.search("[A-Za-z_]", text))


def _render(selected: list[_Method], query: _Question, compress: bool) -> PythonExcerpt:
    sites: dict[_Method, int] = {}
    widths, imports = _allocate(selected, sites)
    if compress:
        sites = {m: n for m in widths if (n := _call_site(m, widths)) is not None}
        if sites:
            # Share the saved space among methods that fit together. The
            # helper must still be shown after we shorten its caller.
            widths, imports = _allocate(list(widths), sites)
    lines: list[ExcerptLine] = []
    context: list[str] = []
    files = {method.file.path: method.file for method in widths}
    for path, file in files.items():
        if context:
            context.append("")
        context.append(f"# {path}")
        if n := imports.get(path):
            lines.append(ExcerptLine(path, n, file.lines[n], None, False))
            context.append(file.lines[n])
        members = sorted((m for m in widths if m.file is file), key=lambda m: m.fn.lineno)
        for method in members:
            context.append(f"# {method.name}")
            previous = method.fn.lineno - 1
            body = (
                [sites[method]]
                if method in sites
                else _focus(method, widths[method] - len(method.signature), query, widths)
            )
            for n in method.signature + body:
                if previous + 1 != n:
                    context.append("    # ...")
                text = file.lines[n]
                lines.append(ExcerptLine(path, n, text, method.name, n in body and _editable(text)))
                context.append(text)
                previous = n
            if method.fn.end_lineno != previous:
                context.append("    # ...")
    return PythonExcerpt(tuple(lines), "\n".join(context))


def _anchors(
    hits: list[tuple[str, int]] | tuple[tuple[str, int], ...],
) -> dict[str, list[tuple[int, int]]]:
    if type(hits) not in (tuple, list) or not 1 <= len(hits) <= 3:
        raise ValueError("Expected one to three ranked hits")
    result: dict[str, list[tuple[int, int]]] = {}
    for rank, hit in enumerate(hits, 1):
        if type(hit) not in (tuple, list) or len(hit) != 2:
            raise ValueError("Expected a path and a line number")
        path, number = hit
        if (
            type(path) is not str
            or len(path) > 1024
            or not repository_path(path)
            or not path.endswith(".py")
            or path.rpartition("/")[2] == ".py"
            or type(number) is not int
            or number < 1
            or any(number == n for _, n in result.get(path, ()))
        ):
            raise ValueError("Expected distinct Python locations with positive line numbers")
        result.setdefault(path, []).append((rank, number))
    return result


def python_edit_excerpt(
    query: str,
    hits: list[tuple[str, int]] | tuple[tuple[str, int], ...],
    sources: dict[str, str],
    *,
    compress_callers: bool = True,
    compact: bool = False,
) -> PythonExcerpt:
    """Select at most 42 original lines (32 per file) from supplied Python sources.

    Supply one to three ranked (repository path, one-based line) pairs and
    exactly their files at one authorized revision. The host checks that
    revision. A unique call to a named helper hit can shorten a caller to
    its signature and call site. Names alone cannot establish a call edge.

    With compact=True, a class described in prose can identify one method
    through its docstring and code. Compact selection drops weak alternatives
    and can narrow a long body around repeated identifiers. This can hide
    useful context.

    Invalid inputs raise ValueError. No eligible body gives an empty excerpt.
    """
    if type(compact) is not bool:
        raise ValueError("Expected a boolean for compact")
    question = _question(query, compact=compact)
    anchors = _anchors(hits)
    if type(compress_callers) is not bool:
        raise ValueError("Expected a boolean for compress_callers")
    if (
        type(sources) is not dict
        or len(sources) != len(anchors)
        or any(type(key) is not str for key in sources)
        or sources.keys() != anchors.keys()
    ):
        raise ValueError("Expected exactly the sources named by the hits")
    ranked = []
    for path, positions in anchors.items():
        source = sources[path]
        if (
            type(source) is not str
            or len(source) > _SOURCE_BYTES
            or len(source.encode()) > _SOURCE_BYTES
        ):
            raise ValueError("Expected a Python source string of at most 256 KiB")
        source = source.replace("\r\n", "\n")
        # Only LF separates physical lines for both the index and the parser.
        lines = ["", *source.removesuffix("\n").split("\n")]
        if "\r" in source or not source or any(n >= len(lines) for _, n in positions):
            raise ValueError("Hit does not identify a physical source line")
        tree, continuations = _parse(source)
        file = _File(
            path, lines, positions, tree, *_imports(tree, lines, rendering=question.rendering)
        )
        ranked.extend(_methods(file, tree, continuations, question))
    # On a named type, break ties in favor of complete logic over one-line accessors.
    ranked.sort(
        key=lambda m: (
            -_score(m, question),
            m.file.hits[0][0],
            m.type_query and m.short_protocol and len(m.body) == 1,
            m.fn.lineno,
            m.file.path,
        )
    )
    selected = _select(ranked, question)
    if len(selected) == 2 and compact and question.repeated:
        helper = _branch_helper(selected[0], selected[1], ranked, question, query)
        if helper:
            pair = [selected[0], helper]
            if compress_callers:
                selected = [helper]
            elif helper in _allocate(pair, {})[0]:
                selected = pair
    return _render(selected, question, compress_callers)
