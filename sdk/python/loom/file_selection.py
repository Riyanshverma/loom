"""Resolve an implementation file before spending a model call on file selection."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from keyword import iskeyword
from pathlib import PurePosixPath
from textwrap import dedent
from typing import Any

from loom.pointers import _TEST_PATH, DOC_WORDS, TEST_WORDS, implementation_path


@dataclass(frozen=True)
class FileSelection:
    """One indexed definition or a search preview for the caller to judge.

    Keep the original replies for inspection and outcome reporting. When path
    is None the preview may itself be partial or abstain.
    """

    path: str | None
    definition: dict[str, Any] | None
    preview: dict[str, Any] | None
    shortlist: tuple[str, ...]


def definition_request(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "include_body": False,
        "include_history": False,
        "include_relationships": False,
        "include_examples": False,
        "include_lessons": False,
        "lead": False,
    }


def preview_request(query: str) -> dict[str, Any]:
    return {
        "query": query,
        "bodies": "preview",
        "top_k": 8,
        "annotate": False,
        "include_lessons": False,
        "llm_legs": "none",
        "rerank": "none",
    }


def repository_path(path: str) -> bool:
    """A single repository-relative file name safe to display on its own line."""
    return (
        path.isprintable()
        and path == path.strip()
        and not path.startswith(("-", "~"))
        and "\\" not in path
        and ":" not in path
        and all(part not in ("", ".", "..", ".git") for part in path.split("/"))
    )


def looks_named(query: str) -> bool:
    """A single ordinary lowercase word is often a topic."""
    parts = query.replace("::", ".").split(".")
    return all(p.isidentifier() for p in parts) and (
        len(parts) > 1 or "_" in query or any(c.isupper() for c in query)
    )


def _complete(reply: Mapping[str, Any]) -> bool:
    coverage, state = reply.get("coverage", {}), reply.get("as_of", {})
    return (
        reply.get("epistemic") != "partial"
        and not any(
            reply.get(k) for k in ("partial", "fanout", "abstain", "truncated", "legs_timed_out")
        )
        and isinstance(coverage, Mapping)
        and coverage.get("complete") is not False
        and isinstance(state, Mapping)
        and not state.get("stale")
        and not any(
            state.get(k) for k in ("memo_stale", "page_stale", "page_fallback", "failing_tiers")
        )
        and state.get("status", "fresh") == "fresh"
    )


def exact_path(query: str, namespace: str, reply: Mapping[str, Any]) -> str | None:
    """Reject alternate resolutions, including a same-named symbol in another scope."""
    definitions = reply.get("definitions")
    if (
        not isinstance(definitions, list)
        or len(definitions) != 1
        or reply.get("ambiguous") is not False
        or not _complete(reply)
        or reply.get("candidates")
        or reply.get("resolved_by")
    ):
        return None
    row = definitions[0]
    if not isinstance(row, Mapping) or row.get("namespace") not in (None, "", namespace):
        return None
    path, name = row.get("path"), row.get("symbol")
    start, end = row.get("start_line"), row.get("end_line")
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or not repository_path(path)
        or not isinstance(name, str)
        or row.get("kind") != "symbol"
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end < 2**32
        or not implementation_path(path)
    ):
        return None
    requested = query.replace("::", ".")
    resolved = name.replace("::", ".")
    return path if resolved == requested or resolved.endswith("." + requested) else None


def _terms(text: str) -> set[str]:
    return {word.lower().removesuffix("s") for word in re.findall("[a-zA-Z]{3,}", text)}


def _named_files(anchors: set[str], candidates: dict[str, str]) -> tuple[str, ...]:
    """Use distinct source owners. An ambiguous member alone can't add a file."""
    matches = [
        {path for path, symbol in candidates.items() if f".{name}." in f".{symbol}."}
        for name in anchors
    ]
    owners = {next(iter(paths)) for paths in matches if len(paths) == 1}
    if len(owners) < 2 or not all(paths & owners for paths in matches):
        return ()
    return tuple(path for path in candidates if path in owners)


_DEFINITION_REQUEST = (
    r"(?:where\s+is\s+({name})\s+(?:defined|declared|implemented)"
    r"|(?:(?:which|what)\s+file\s+(?:defines|declares|implements)"
    r"|(?:show|find|locate|where\s+is)\s+(?:the\s+)?(?:definition|declaration|implementation)\s+of)"
    r"\s+({name}))"
)
_REFERENCE = r"[a-z_]\w*(?:(?:::|\.)[a-z_]\w*)*(?:\(\))?"
_DEFINITION_QUESTION = re.compile(
    _DEFINITION_REQUEST.format(name=rf"(?:`{_REFERENCE}`|{_REFERENCE})") + r"[.?]?", re.I
)


def definition_reference(query: str) -> tuple[str, bool]:
    """Return the name and whether the question asks for an implementation."""
    match = _DEFINITION_QUESTION.fullmatch(query)
    if not match:
        return query, False
    # A qualified name can itself contain the word "implementation".
    start, end = match.span(1 if match[1] else 2)
    name = query[start:end].strip("`").removesuffix("()")
    return name, "implement" in (query[:start] + query[end:]).lower()


_EXCLUSION = re.compile(
    r"(?<!\.)(?<!::)\b(?:without|except|excluding|but\s+not|rather\s+than|instead\s+of)\b|,\s*not\b",
    re.I,
)
_SEPARATE_REQUEST = re.compile(
    r"(?<!\.)(?<!::)\b(?:tests|test\s+(?:for|of|cases?|suites?)|fixtures?|examples?|"
    r"docs?|documentation|documented|tutorials?|readme|unless|"
    r"(?:and|or)\s+(?:how|why|what|which|where|who))\b",
    re.I,
)
_CONDITION = re.compile(
    r"(?<!\.)(?<!::)\b(?:if|when|whenever|provided|assuming|while|whereas|although|though|but)\b",
    re.I,
)


_QUESTION_START = re.compile(r"(?:how|why|what|which|where|who|find|show|locate)\b", re.I)


def _separate_request(query: str) -> bool:
    # "Message dispatch" can be one topic. "read_frame for retries" has a qualifier.
    definition = _DEFINITION_QUESTION.match(query)
    return bool(
        _EXCLUSION.search(query)
        or _SEPARATE_REQUEST.search(query)
        or "?" in query.rstrip()[:-1]
        or sum(bool(_QUESTION_START.match(s.strip())) for s in re.split(r"[.!;]\s+", query)) > 1
        or (
            definition
            and re.match(
                r"\s+(?:for|in|with|when|under|during|on|after|before)\b",
                query[definition.end() :],
                re.I,
            )
        )
    )


def _needs_context(query: str) -> bool:
    """One matching name cannot settle a condition or identify a test or document."""
    if query.isidentifier() or _DEFINITION_QUESTION.fullmatch(query.strip()):
        return False
    return _separate_request(query) or bool(_CONDITION.search(query))


def _supports_question(query: str, rows: list[Any], path: str) -> bool:
    """A verified opening can corroborate both sides of one condition."""
    if not _needs_context(query):
        return True
    parts = _CONDITION.split(query)
    if len(parts) != 2 or _separate_request(query):
        return False
    opening = next(row["body"] for row in rows if row["path"] == path)
    common = _QUESTION_WORDS | {
        "does",
        "that",
        "this",
        "will",
        "would",
        "could",
        "should",
        "have",
        "then",
    }
    words = {word.lower() for word in re.findall("[a-zA-Z]{4,}", opening)} - common
    left, right = (words & set(re.findall("[a-z]{4,}", part.lower())) for part in parts)
    return bool(left and right - left)


def _incidental_file(query: str, stem: str) -> bool:
    """A name only in the target of a later action may identify the wrong file."""
    first, *later = re.split(r"\b(?:and|or|then)\b", query, flags=re.I)
    if not later:
        return False
    # In "decode a frame and save it in the ledger", the ledger can
    # receive the result without implementing either operation.
    subjects = [first]
    for part in later:
        subjects.append(
            re.split(r"\b(?:in|into|to|for|from|on|with)\b", part, maxsplit=1, flags=re.I)[0]
        )
    key = _root(stem)
    return not any(
        _root(word) == key or (len(stem) >= 4 and word.startswith(stem.lower()))
        for word in re.findall("[a-z]{3,}", " ".join(subjects).lower())
    )


def _file_match(query: str, candidates: dict[str, str]) -> tuple[str, ...]:
    """A file has to win on both rank and name. Check competing directories too."""
    words = _terms(query)
    first = next(iter(candidates))
    stem = PurePosixPath(first).stem.strip("_")
    if not stem.isalpha() or not _terms(stem):
        return ()
    if not _terms(stem) <= words and not (
        len(stem) >= 4 and any(word.startswith(stem.lower()) for word in words)
    ):
        return ()
    if _incidental_file(query, stem):
        return ()
    root = set(PurePosixPath(first).parent.parts)
    for other in candidates:
        if other == first:
            continue
        file = PurePosixPath(other)
        if words & _terms(file.stem) or any(
            words & _terms(folder) for folder in set(file.parent.parts) - root
        ):
            return ()
    return (first,)


def preview_opening(row: Mapping[str, Any]) -> list[str] | None:
    """Check the preview wire bounds before printing source. Only LF ends a line."""
    start, end = row.get("start_line"), row.get("end_line")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end < 2**32:
        return None
    body, hint = row.get("body"), row.get("next")
    if row.get("granularity") == "card":
        return [] if row.get("elided") is True and body == "" and hint == "code.read" else None
    if (
        row.get("granularity") != "preview"
        or row.get("elided") is not False
        or not isinstance(hint, str)
        or not re.fullmatch(r"code\.read expected_commit=[0-9a-f]{40}", hint)
        or not isinstance(body, str)
    ):
        return None
    lines = []
    previous = start - 1
    for line in body.removesuffix("\n").split("\n", 3):
        match = re.fullmatch(r"([1-9][0-9]{0,9})\t(.{0,144})", line.removesuffix("\r"))
        if not match or not previous < (number := int(match[1])) <= min(end, start + 2):
            return None
        lines.append(f"{number}  {match[2]}")
        previous = number
    return lines


def _preview_files(rows: list[Any], namespace: str, commit: str) -> dict[str, str]:
    candidates: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            return {}
        path, symbol = row.get("path"), row.get("symbol")
        if (
            row.get("namespace") not in (None, "", namespace)
            or not isinstance(path, str)
            or len(path) > 1024
            or not repository_path(path)
            or not isinstance(symbol, str)
            or path in seen
            or not preview_opening(row)
            or row.get("next") != f"code.read expected_commit={commit}"
        ):
            return {}
        seen.add(path)
        if implementation_path(path):
            candidates[path] = symbol.replace("::", ".")
    return candidates


def _ordered_anchors(query: str) -> tuple[str, ...]:
    # Check identifier continuations too. Splitting at a combining mark can
    # turn the suffix of an unrelated name into a requested declaration.
    text = "".join(c if c in ".:" or ("a" + c).isidentifier() else " " for c in query)
    names = (word.strip(".:").replace("::", ".") for word in text.split())
    return tuple(
        dict.fromkeys(
            name
            for name in names
            if all(part.isidentifier() for part in name.split("."))
            and (
                "_" in name
                or "." in name
                or (not name.isupper() and any(c.isupper() for c in name[1:]))
            )
        )
    )


def _anchors(query: str) -> set[str]:
    return set(_ordered_anchors(query))


def _declarations(
    query: str, anchors: set[str], rows: list[Any], files: dict[str, str]
) -> tuple[str, ...]:
    """A bare verb can name both an API function and an implementation method."""
    if query.isidentifier():
        matches = tuple(
            row["path"]
            for row in rows
            if row["path"] in files
            and row.get("kind") in ("function", "method")
            and files[row["path"]].rsplit(".", 1)[-1] == query
        )
        return matches if len(matches) >= 2 else ()
    if len(rows) != 1 or len(anchors) != 1 or looks_named(query):
        return ()
    path, symbol = next(iter(files.items()))
    if rows[0].get("kind") not in ("function", "method", "class", "class_skeleton"):
        return ()
    return (path,) if ("." + symbol).endswith("." + next(iter(anchors))) else ()


def _checked_files(namespace: str, preview: Mapping[str, Any]) -> dict[str, str]:
    state = preview.get("as_of")
    rows = preview.get("results")
    if (
        preview.get("retrieval_risk") != "low"
        or preview.get("pick_confidence") == "low"
        or preview.get("degraded")
        or preview.get("note")
        not in (
            None,
            "",
            'Preview omits results. Use bodies="auto" to page the ranking.',
        )
        or not _complete(preview)
        or not isinstance(state, Mapping)
        or state.get("status") != "fresh"
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 3
    ):
        return {}
    commit = state.get("commit")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        return {}
    return _preview_files(rows, namespace, commit)


_WHERE = re.compile(
    r"(?<!\.)(?<!::)\bwhere\s+(?:is|are|was|were|do|does|did|can|could|should|would|will|"
    r"may|might|has|have|to)\b",
    re.IGNORECASE,
)


def _locations(query: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Hold back a short list when the query asks for more locations."""
    if len(paths) > 1 and _EXCLUSION.search(query):
        return ()
    # Count question phrases so a SQL keyword or Query.where cannot add a question.
    questions = _WHERE.finditer(query)
    for count, _ in enumerate(questions, start=1):
        if count > len(paths):
            return ()
    return paths


def _choices(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    anchors = _anchors(query)
    chosen = _declarations(query, anchors, rows, files)
    if not chosen:
        chosen = _named_files(anchors, files) if anchors else _file_match(query, files)
    if len(chosen) == 1 and not _supports_question(query, rows, chosen[0]):
        return ()
    if any(r["path"] in chosen and r.get("via") != "both" for r in rows):
        return ()
    return _locations(query, chosen)


def _root(word: str) -> str:
    """Match a plural or gerund to the spelling in a declaration."""
    word = word.lower().removesuffix("s")
    if len(word) > 6 and word.endswith("ing"):
        return word[:-3]
    return word.removesuffix("e") if len(word) > 4 else word


def _python_names(row: Mapping[str, Any]) -> tuple[str, str] | None:
    if not row["path"].endswith(".py") or row.get("kind") not in (
        "function",
        "method",
        "class",
        "class_skeleton",
    ):
        return None
    parts = row["symbol"].split("::")
    leaf = parts[-1]
    if not leaf.isascii() or not leaf.isidentifier():
        return None
    lines = (line.partition("\t")[2] for line in row["body"].split("\n"))
    source = next((line for line in lines if not line.lstrip().startswith("@")), "")
    owner = parts[-2] if len(parts) > 2 else ""
    if len(leaf) > len(source) or bool(owner) != source.startswith((" ", "\t")):
        return None
    if row["kind"].startswith("class"):
        pattern = rf"class {leaf}[ \t]*[(:]"
    else:
        pattern = rf"(?:async )?def {leaf}[ \t]*\("
    return (owner, leaf) if re.match(pattern, source.lstrip()) else None


def _python_stub(lines: list[str], *, complete: bool) -> bool:
    """Check the function's own statements after an optional docstring."""
    try:
        nodes = ast.parse(dedent("\n".join(lines))).body
    except (SyntaxError, ValueError, RecursionError):
        # A three-line preview can end inside a signature or expression.
        return False
    if not nodes or not isinstance(nodes[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    function = nodes[0]
    body = function.body[1:] if ast.get_docstring(function) is not None else function.body
    if not body:
        return complete
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Raise):
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        if isinstance(exc, ast.Name):
            return exc.id == "NotImplementedError"
        return (
            isinstance(exc, ast.Attribute)
            and exc.attr == "NotImplementedError"
            and isinstance(exc.value, ast.Name)
            and exc.value.id == "builtins"
        )
    return isinstance(stmt, ast.Pass) or (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


# Only a simple signature with a visible body. A Go prototype can also be a
# function chunk, and the brace of an anonymous return type starts no body.
_GO_SIGNATURE = r"([A-Za-z_]\w*)[ \t]*\([\w \t,.*\[\]]*\)[ \t]*"
_GO_TYPE = r"(?:\[\]|\*)?(?!(?:interface|struct)\b)[A-Za-z_]\w*(?:\.\w+)?"
_GO_FUNCTION = re.compile(r"func[ \t]+" + _GO_SIGNATURE + rf"(?:{_GO_TYPE}[ \t]*)?\{{", re.ASCII)
_GO_METHOD = re.compile(
    r"func[ \t]+\((?:[A-Za-z_]\w*[ \t]+)?\*?([A-Za-z_]\w*)\)[ \t]+"
    + _GO_SIGNATURE
    + rf"(?:(?:{_GO_TYPE}|\([\w \t,.*\[\]]+\))[ \t]*)?\{{",
    re.ASCII,
)
_TS_FUNCTION = re.compile(
    r"(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function[ \t]+"
    r"([A-Za-z_]\w*)[ \t]*\([\w \t,.?:<>\[\]]*\)[ \t]*"
    r"(?::[ \t]*(?!(?:keyof|readonly)\b)[\w.]+(?:<[\w.]+>)?(?:\[\])?[ \t]*)?\{",
    re.ASCII,
)


def _function_names(row: Mapping[str, Any]) -> tuple[str, str] | None:
    """Match the owner and function against the source opening."""
    if row.get("kind") not in ("function", "method"):
        return None
    path = row["path"]
    scope, _, leaf = row["symbol"].partition("::")
    number, _, source = row["body"].partition("\n")[0].partition("\t")
    if number != str(row["start_line"]):
        return None  # The preview can omit a long first line.
    if path.endswith(".py"):
        # Only the test-backed suggestion needs a complete opening. A partial
        # declaration still competes with other matches in prose questions.
        if scope != path[:-3].replace("/", ".") or any(
            not name.isidentifier() or iskeyword(name) for name in leaf.split("::")
        ):
            return None
        lines = [line.partition("\t")[2] for line in row["body"].removesuffix("\n").split("\n")]
        complete = len(lines) == row["end_line"] - row["start_line"] + 1
        while lines and lines[0].lstrip().startswith("@"):
            if re.match(
                r"@[ \t]*(?:\w+\.)*(?:overload|abstractmethod|abstractproperty)\b",
                lines.pop(0).lstrip(),
            ):
                return None
        if (
            not lines
            or not lines[0].rstrip().endswith(":")
            or _python_stub(lines, complete=complete)
        ):
            return None
        return _python_names(row)
    if path.endswith(".go"):
        directory, _, package = scope.rpartition(".")
        if (
            directory != (path.rpartition("/")[0].replace("/", ".") or "/")
            or not package.isidentifier()
        ):
            return None
        if method := _GO_METHOD.match(source):
            return (method[1], method[2]) if leaf == f"{method[1]}::{method[2]}" else None
        match = _GO_FUNCTION.match(source)
    elif path.endswith((".ts", ".tsx", ".mts", ".cts")):
        if scope != path.rsplit(".", 1)[0].replace("/", "."):
            return None
        match = _TS_FUNCTION.match(source)
    else:
        return None
    return ("", match[1]) if row["kind"] == "function" and match and match[1] == leaf else None


def _spelling(name: str, *, all_words: bool = False) -> tuple[str, ...]:
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    pattern = r"[A-Za-z]+" if all_words else r"[A-Za-z]{3,}"
    return tuple(_root(word) for word in re.findall(pattern, words))


def _parts(name: str) -> set[str]:
    return set(_spelling(name))


def _dependencies(
    anchors: set[str], words: list[str], names: dict[str, tuple[str, str]], files: dict[str, str]
) -> tuple[str, ...]:
    """Keep both ends of a named dependency, even if one uses prose."""
    if len(names) != 2 or not all(
        sum(f".{anchor}." in f".{files[p]}." for p in names) == 1 for anchor in anchors
    ):
        return ()
    terms = {_root(w) for w in words}
    pairs = {a.lower() + b.lower() for a, b in zip(words, words[1:], strict=False)}
    for owner, leaf in names.values():
        if not any(
            name in anchors
            or name.lower() in pairs
            or (len(parts := _parts(name)) >= 2 and parts <= terms)
            for name in (owner, leaf)
        ):
            return ()
    return tuple(names)


def _prose_files(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    words = re.findall(r"\b[A-Za-z]{3,}\b", query)
    names = {r["path"]: pair for r in rows if r["path"] in files and (pair := _python_names(r))}
    if anchors := _anchors(query):
        return _dependencies(anchors, words, names, files) if len(rows) == 2 else ()
    if len(words) < 2:
        return ()
    terms = {_root(word) for word in words}
    if not any(path.endswith(".py") for path in files):
        # A file stem repeating one word of the function adds no evidence.
        names = {
            row["path"]: pair
            for row in rows
            if row["path"] in files
            and (pair := _function_names(row))
            and not pair[0]
            and len(terms & _parts(pair[1])) >= 2
        }
    capitals = {_root(w) for w in words if w.isupper()}
    explicit = []
    matches = []
    for path, (owner, leaf) in names.items():
        module = PurePosixPath(path).stem.strip("_")
        member = terms & _parts(leaf)
        scope = terms & _parts(owner)
        # Repeating that filename in a class or function adds no evidence.
        if scope | member == {_root(module)} and _incidental_file(query, module):
            continue
        # Exact case can disambiguate two files that share a common noun.
        if owner in words and owner[:1].isupper():
            if path != rows[0]["path"]:
                return ()
            explicit.append(path)
        elif capitals & scope and len(scope | member) > 1:
            explicit.append(path)
        if (
            (
                len(words) == 2
                and leaf.lower().strip("_") == "".join(words).lower().removesuffix("s")
            )
            or (_root(module) in terms and member)
            or (not owner and len({t for t in member if len(t) > 4}) >= 2)
            or (scope & member and (path == rows[0]["path"] or _root(owner) in member))
        ):
            matches.append(path)
    if explicit:
        return tuple(explicit) if len(explicit) == 1 else ()
    return tuple(matches) if len(matches) == 1 else ()


def _specific_module(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    # A compound module name and its opening can corroborate a more specific topic.
    phrase = re.match(r"([A-Za-z]{3,}) ([A-Za-z]{3,})\b", query)
    if not phrase:
        return ()
    for row in rows:
        path = row["path"]
        if (
            path in files
            and path.endswith(".py")
            and row.get("lexical_rank") == 1
            and _root(PurePosixPath(path).stem.strip("_")) == phrase[1].lower() + _root(phrase[2])
            and phrase[0].lower() in row["body"].lower()
        ):
            return (path,)
    return ()


_QUESTION_WORDS = frozenset("where when what which who whom whose why how from with into".split())


def _tested_function(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    """A test can corroborate a topic when it crowds out other implementations."""
    if len(files) != 1 or len(rows) != 3 or _anchors(query):
        return ()
    tokens = re.findall("[a-zA-Z]+", query)
    if any(c in query for c in "`()") or any(word != "I" and word.istitle() for word in tokens[1:]):
        return ()
    words = {word.lower() for word in tokens}
    singular = {word.removesuffix("es" if word.endswith("sses") else "s") for word in words}
    if (
        (words | singular) & (TEST_WORDS | DOC_WORDS)
        or {"from", "to"} <= words
        or "?" in query[:-1]
    ):
        return ()
    if re.search(
        r"\b(?:and|or|both|between|across|through|trace|follow|files|calls?|callers?"
        r"|examples?|specs?|(?:re|unit|doc)?test\w*|document\w*|docstring\w*)\b",
        query,
        re.I,
    ):
        return ()
    path = next(iter(files))
    tests = [row for row in rows if row["path"] != path]
    suffix = PurePosixPath(path).suffix
    extensions = (
        (suffix,)
        if suffix in (".py", ".go")
        else (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
    )
    if any(len(r["symbol"]) > 2048 for r in rows) or any(
        not r["path"].endswith(extensions) or not _TEST_PATH.search(r["path"]) for r in tests
    ):
        return ()
    source = next(row for row in rows if row["path"] == path)
    names = _function_names(source)
    if not names:
        return ()
    terms = {_root(word) for word in words - _QUESTION_WORDS}
    topics = {t for t in terms if len(t) >= 4} & _parts(" ".join(names)) & _parts(source["body"])
    for test in tests:
        caption = _parts(test["symbol"].split("::")[-1]) & _parts(test["body"])
        filename = _parts(PurePosixPath(test["path"]).stem)
        if test.get("via") == "both" and topics & (filename | caption):
            return (path,)
    return ()


def shortlist(query: str, namespace: str, preview: Mapping[str, Any]) -> tuple[str, ...]:
    """Suggest implementation files for triage. The caller keeps the full preview."""
    files = _checked_files(namespace, preview)
    if not files:
        return ()
    rows = preview["results"]
    choices = _choices(query, rows, files)
    if not query.isascii() or len(query) > 256:
        return choices
    if query.isidentifier():
        candidates = [
            r for r in rows if r["path"] in files and r["symbol"].split("::")[-1] == query
        ]
        if any(r.get("via") != "both" or not _python_names(r) for r in candidates):
            return choices
        modules = [r["path"] for r in candidates if r["symbol"].count("::") == 1]
        return tuple(modules) if len(modules) == 1 else choices
    if choices:
        if len(choices) != 1 or _anchors(query):
            return choices
        proposed = _specific_module(query, rows, files)
    else:
        proposed = _prose_files(query, rows, files) or _tested_function(query, rows, files)
    if len(proposed) == 1 and not _supports_question(query, rows, proposed[0]):
        return ()
    if any(r["path"] in proposed and r.get("via") != "both" for r in rows):
        return choices
    return _locations(query, proposed or choices)


def _first_file(
    topic: str, rows: list[Any], files: dict[str, str], choices: tuple[str, ...]
) -> str | None:
    if len(files) == 1 and len(choices) == 1:
        return choices[0]
    if not topic.isidentifier():
        return None
    # Match the module declaration itself, including case and indentation.
    name = re.escape(topic)
    declaration = re.compile(rf"[0-9]+\t(?:(?:async )?def {name}[ \t]*\(|class {name}[ \t]*[(:])")
    if not any(row["symbol"] for row in rows):
        # A blank anonymous opening has no source that can distinguish the files.
        if any(line.partition("\t")[2].strip() for r in rows for line in r["body"].split("\n")):
            return None
        matches = [r for r in rows if r.get("via") != "vector"]
    else:
        matches = [
            r
            for r in rows
            if r["path"].endswith(".py")
            and r.get("kind") in ("function", "class", "class_skeleton")
            and files.get(r["path"], "").rsplit(".", 1)[-1] == topic
            and declaration.match(r["body"])
        ]
    if len(matches) == 1 and matches[0].get("via") == "both" and matches[0]["path"] in files:
        return str(matches[0]["path"])
    return None


def tool_files(
    topic: str, namespace: str, preview: Mapping[str, Any]
) -> tuple[str | None, tuple[str, ...]]:
    """Choose display order and hints from the same verified server ranking."""
    files = _checked_files(namespace, preview)
    if not files:
        return None, ()
    rows = preview["results"]
    choices = _choices(topic, rows, files)
    first = _first_file(topic, rows, files, choices)
    return first, choices if not first or first in choices else ()
