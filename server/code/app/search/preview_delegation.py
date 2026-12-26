"""Keep one implementation slot when a Python wrapper only forwards a call."""

from __future__ import annotations

import re

from server.code.app.search import delivery
from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    asks_for_docs,
    asks_for_tests,
    is_generated_file,
)
from server.code.app.search.state import _SearchState
from server.code.domain.index.question_kind import RESPONSIBILITY
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.core.ch_errors import is_passing_state
from server.core.errors import BACKEND_NOT_NOW
from server.observability import degradations

_MAX_BODY_CHARS = 6000  # not a setting: bound inspection to a single default retrieval chunk
_MIN_DOC_CHARS = 80  # not a setting: short summaries often repeat across unrelated methods


def preview_terms(st: _SearchState, query: str, report: str) -> frozenset[str]:
    """Only plain questions about an implementation can trade a wrapper for another file."""
    return plain_preview(st, query, report) if st.shape == "hybrid" else frozenset()


def plain_preview(st: _SearchState, query: str, report: str) -> frozenset[str]:
    result = st.result
    if (
        result.route != "hybrid"
        or str(st.work.get("question_kind")) != RESPONSIBILITY
        or result.path_prefix
        or st.constrained
        or st.reranked
        or st.intent
        or st.history_units
        or st.history_rows
        or st.definition_rows
        or result.pick_confidence
        or result.partial
        or result.abstain
        or asks_for_tests(query)
        or asks_for_docs(query)
        or not delivery.eligible(query, report)
    ):
        return frozenset()
    terms = frozenset(re.findall(r"\w+", query.lower()))
    if terms & {"api", "wrapper", "wrappers", "delegate", "entrypoint"}:
        return frozenset()
    return terms - _QUERY_STOPWORDS


# Accept only a direct return or the unchanged value yielded by a context manager.
# The restricted argument lists exclude nested calls, strings and comments.
_FORWARD = re.compile(
    r"with (?P<owner>\w+)\([\w.,=* ]*\) as (?P<receiver>\w+): "
    r"(?:(?P<context>with)|return) (?P=receiver)\.(?P<name>\w+)\([\w.,=* ]*\)"
    r"(?(context) as (?P<value>\w+): yield (?P=value))"
)


def _documented(unit: CodeUnit, name: str) -> tuple[str, str]:
    # A complete indexed function has its documentation before the physical lines.
    # Only trust that prefix when it also occurs as the function's own docstring.
    if len(unit.body) > _MAX_BODY_CHARS:
        return "", ""
    lines = unit.body.removesuffix("\n").split("\n")
    start = len(lines) - (unit.end_line - unit.start_line + 1)
    if start < 1:
        return "", ""
    lead = " ".join(" ".join(lines[:start]).split())
    header, _, rest = " ".join(lines[start:]).partition('"""')
    doc, _, body = rest.partition('"""')
    if len(lead) < _MIN_DOC_CHARS or lead != " ".join(doc.split()) or f"def {name}(" not in header:
        return "", ""
    return lead, " ".join(body.split())


def _function(unit: CodeUnit) -> bool:
    return (
        unit.kind == "function"
        and unit.via == "both"
        and unit.path.endswith(".py")
        and not is_test_path(unit.path)
        and not is_generated_file(unit.path)
    )


def _pairs(files: list[CodeUnit], terms: frozenset[str]) -> list[tuple[int, int, str, str]]:
    """Find possible module functions and their earlier methods using locations alone."""
    pairs = []
    for i, wrapper in enumerate(files):
        module, _, name = wrapper.symbol.partition("::")
        if not name.isidentifier() or name.lower() in terms or not _function(wrapper):
            continue
        for j, method in enumerate(files[:i]):
            scope, _, leaf = method.symbol.rpartition("::")
            parent, _, owner = scope.rpartition("::")
            if (
                leaf != name
                or not owner.isidentifier()
                or not parent
                or parent.partition(".")[0] != module.partition(".")[0]
                or not _function(method)
            ):
                continue
            pairs.append((i, j, name, owner))
    return pairs


async def _load(
    repo: CodeRepo, org: str, ns: str, model: str, candidates: dict[int, CodeUnit]
) -> dict[int, CodeUnit]:
    """Accept one live row per ranked location. Never put indexed bodies on the page."""
    keys = [(u.path, u.unit_id) for u in candidates.values()]
    try:
        rows = await repo.chunks_by_keys(org, ns, model, keys)
    except Exception as exc:
        # Temporary read failures keep the ranking. A refusal must reach the caller.
        if not isinstance(
            exc, (*BACKEND_NOT_NOW, TimeoutError, ConnectionError)
        ) and not is_passing_state(exc):
            raise
        degradations.partial("code_index", "preview_delegation_unavailable", exc)
        return {}
    if len(rows) != len(keys):
        return {}
    live = {(u.path, u.unit_id): u for u in map(unit_from_chunk, rows)}
    out: dict[int, CodeUnit] = {}
    for index, original in candidates.items():
        hit = live.get((original.path, original.unit_id))
        if (
            not hit
            or not hit.body
            or hit.kind != original.kind
            or hit.symbol != original.symbol
            or hit.start_line != original.start_line
            or hit.end_line != original.end_line
        ):
            return {}
        out[index] = hit
    return out


async def delegate_slot(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[CodeUnit],
    other: CodeUnit,
    terms: frozenset[str],
    model: str | None,
) -> int | None:
    """Keep the higher method and consider only the next distinct, named source owner."""
    if not _function(other) or not any(
        part.lower() in terms for part in other.symbol.split("::")[1:-1]
    ):
        return None
    pairs = _pairs(files, terms)
    if not pairs:
        return None
    if model is None:
        if not other.body:
            return None
        units = dict(enumerate(files))
    else:
        needed = {k: files[k] for i, j, _, _ in pairs for k in (i, j)}
        needed[len(files)] = other
        units = await _load(repo, org, ns, model, needed)
        if not units:
            return None
    for i, j, name, owner in pairs:
        lead, body = _documented(units[i], name)
        if not lead or lead != _documented(units[j], name)[0]:
            continue
        match = _FORWARD.fullmatch(body)
        if match and match["owner"] == owner and match["name"] == name:
            return i
    return None
