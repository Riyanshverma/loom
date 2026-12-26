"""A first-page file preview. Only the indexed blob can supply physical source lines."""

from __future__ import annotations

import asyncio
import re
from io import StringIO

from starlette.exceptions import HTTPException

from server.code.api.models_common import _safe_path
from server.code.api.models_read import CodeReadRange
from server.code.app import read
from server.code.app.index.denylist import under_prefixes
from server.code.app.search.preview_delegation import delegate_slot, plain_preview
from server.code.app.search.priors import is_generated_file, is_prose_path
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.test_conventions import TEST_PAYLOAD_PATH_PATTERN, is_test_unit_path
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from server.code.store.index import CodeRepo, is_noise_path
from server.code.store.index import is_test_path as is_index_test_path
from server.core import ch
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations

_MAX_PATHS = 5  # not a setting: the file count in the paths contract
_MAX_FILES = 3  # not a setting: fixed preview bounds in the wire contract
_MAX_LINES = 3  # not a setting: fixed preview bounds in the wire contract
_LINE_CHARS = 144
_MAX_SECONDS = 0.5  # not a setting: the optional verification's share of one search
_PAGE_RESERVE_MS = 50  # not a setting: leave time for the freshness check
_MAX_BYTES = 2_000_000  # not a setting: all three blob reads share this bound

_WHERE = re.compile(r"\bwhere\s+(?:is|are|does|do)\b", re.I)
# Test runners can use any source extension. Also protect mirrored test modules.
_TEST_SUPPORT = re.compile(
    r"(?:^|/)(?:e2e|cypress|__tests__|(?:[^/]+[_-])?(?:tests?|specs?))(?:/|\.[^/]+$)", re.I
)
_OTHER_INTENT = re.compile(
    r"\b(?:specs?|examples?|cases?|suites?|fixtures?|assertions?|mocks?|coverage|"
    r"jest|vitest|mocha|junit|rspec|cypress|playwright|e2e|end[- ]to[- ]end|"
    r"(?:re|unit|doc|py|g)?test\w*|"
    r"docs?|document\w*|docstring\w*|guides?|tutorials?|manuals?|readmes?|changelogs?)\b",
    re.I,
)


def _location_questions(query: str) -> int:
    """Count explicit requests for a location, without treating alternatives as two requests."""
    # An explicit path can have an extension the file detector does not recognize.
    if re.search(r"[\n\r/\\]|\.\w", query) or _OTHER_INTENT.search(query):
        return 0
    parts = _WHERE.split(query)
    if len(parts) == 2:
        return 1
    if len(parts) == 3 and parts[1].rstrip().lower().endswith((" and", "?")):
        return 2
    return 0


def set_preview_intent(
    st: _SearchState,
    query: str,
    report: str,
    extra_terms: list[str] | None,
    kind_prior: str | None,
    connectivity: str,
) -> None:
    # Long location questions can take the issue route. Only hybrid questions
    # can use a wrapper's body to find its implementation.
    locations = 0
    if not (report or extra_terms or kind_prior) and connectivity == "off":
        locations = _location_questions(query)
    if st.shape == "hybrid" or locations:
        terms = plain_preview(st, query, report)
        st.result.preview_terms = terms if st.shape == "hybrid" else frozenset()
        st.result.preview_locations = locations if terms else 0


def preview_source_path(path: str) -> bool:
    """A file eligible for promotion as implementation evidence in a preview."""
    return not (
        is_test_path(path)
        or is_test_unit_path(path)
        or is_index_test_path(path)
        or _TEST_SUPPORT.search(path)
        or re.search(TEST_PAYLOAD_PATH_PATTERN, path)
        or is_noise_path(path)
        or is_prose_path(path)
        or path.endswith((".d.cts", ".d.mts"))
        or is_generated_file(path)
    )


def _source_function(unit: CodeUnit) -> bool:
    return unit.kind == "function" and unit.via == "both" and preview_source_path(unit.path)


def _test_slots(
    files: list[CodeUnit], others: list[CodeUnit], locations: int
) -> list[tuple[int, CodeUnit]]:
    """Keep the strongest test. Two tests can corroborate a single implementation."""
    tests = [i for i, u in enumerate(files) if is_test_path(u.path)]
    if not locations or len(tests) < 2:
        return []
    if len(tests) < len(files) and (locations < 2 or not any(_source_function(u) for u in files)):
        return []
    sources = [u for u in others if _source_function(u)]
    return list(zip(reversed(tests[1:]), sources, strict=False))


def _distinct_files(org: str, ns: str, units: list[CodeUnit], limit: int) -> list[CodeUnit]:
    cfg = repo_for_namespace(org, ns)
    prefixes = cfg.path_prefixes if cfg else ()
    files: list[CodeUnit] = []
    for u in units:
        if (
            not 1 <= u.start_line <= u.end_line < 2**32
            or len(u.path) > 1024
            or not _safe_path(u.path)
            or "\0" in u.path
            or not under_prefixes(prefixes, u.path)
            or any(f.path == u.path for f in files)
        ):
            continue
        files.append(u)
        if len(files) == limit:
            break
    return files


def _card(u: CodeUnit) -> CodeUnit:
    return CodeUnit(
        unit_id=u.unit_id,
        path=u.path,
        start_line=u.start_line,
        end_line=u.end_line,
        symbol=u.symbol,
        kind=u.kind,
        tier=u.tier,
        score=u.score,
        via=u.via,
        lexical_rank=u.lexical_rank,
        vector_rank=u.vector_rank,
        elided=True,
        granularity="card",
        next="code.read",
    )


async def _locations(
    repo: CodeRepo,
    org: str,
    ns: str,
    units: list[CodeUnit],
    budget: int,
    result: CodeSearchResult,
    limit: int,
) -> tuple[list[CodeUnit], int]:
    extra = 2 if result.preview_locations else int(bool(result.preview_terms))
    ranked = _distinct_files(org, ns, units, limit + extra)
    files, others = ranked[:limit], ranked[limit:]
    cards: list[CodeUnit] = []
    spent = 0
    for u in files:
        card = _card(u)
        cost = estimate_unit_tokens(card)
        if budget and spent + cost > budget:
            return cards, spent
        cards.append(card)
        spent += cost
    if not others:
        return cards, spent
    delegate = (
        await delegate_slot(
            repo, org, ns, files, others[0], result.preview_terms, result.preview_model
        )
        if result.preview_terms
        else None
    )
    swaps = (
        [(delegate, others[0])]
        if delegate is not None
        else _test_slots(files, others, result.preview_locations)
    )
    for slot, replacement in swaps:
        card = _card(replacement)
        total = spent - estimate_unit_tokens(cards[slot]) + estimate_unit_tokens(card)
        if budget and total > budget:
            break
        cards.pop(slot)
        cards.append(card)
        spent = total
        if delegate is not None:
            result.retrieval_work["preview_delegates"] = 1
    return cards, spent


async def _verify(
    repo: CodeRepo,
    org: str,
    ns: str,
    spans: list[CodeReadRange],
    indexed_extents: dict[str, tuple[int, str | None]],
    budget: Budget | None,
    reader: read.PreviewReader | None,
) -> bool:
    seconds = _MAX_SECONDS
    if budget is not None:
        seconds = min(seconds, (budget.left_ms() - _PAGE_RESERVE_MS) / 1000)
        if seconds <= 0:
            budget.drop("preview skipped")
            return False
    try:
        with ch.stops_when_cut(), ch.statement_timeout(seconds):
            async with asyncio.timeout(seconds):
                await read.fill_verified_ranges(
                    repo,
                    org,
                    ns,
                    spans,
                    max_source_bytes=_MAX_BYTES,
                    indexed_extents=indexed_extents,
                    preview_reader=reader,
                )
        return True
    except Exception as exc:
        # An optional source read may fail. Authorization failures must reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        if isinstance(exc, TimeoutError) and budget is not None and seconds < _MAX_SECONDS:
            budget.drop("preview cut at the deadline")
        else:
            degradations.partial("code_index", "preview_unavailable", exc)
        return False


def _lines(span: CodeReadRange) -> list[str]:
    if (
        span.status != "complete"
        or len(span.windows) != 1
        or not re.fullmatch("[a-f0-9]{40}", span.indexed_commit)
    ):
        return []
    window = span.windows[0]
    if (window.start_line, window.end_line) != (span.start_line, span.end_line):
        return []
    # Count only LF, keep tabs and CRLF, and omit a long line rather than quote a prefix.
    lines = list(StringIO(window.text, newline="\n"))
    if len(lines) != span.end_line - span.start_line + 1:
        return []
    return [
        f"{n}\t{line}"
        for n, line in enumerate(lines, span.start_line)
        if len(line.removesuffix("\n").removesuffix("\r")) <= _LINE_CHARS
    ]


async def serve_preview(
    repo: CodeRepo,
    org: str,
    ns: str,
    res: CodeSearchResult,
    ranked: list[CodeUnit],
    token_budget: int,
    *,
    paths_only: bool,
) -> None:
    # A file shortlist is not a contiguous page of the unit pool.
    res.units, res.tokens_returned = await _locations(
        repo, org, ns, ranked, token_budget, res, _MAX_PATHS if paths_only else _MAX_FILES
    )
    res.preview_terms = frozenset()
    res.preview_model = None
    res.preview_locations = 0
    if len(res.units) < max(len(ranked), len(res.pool)):
        res.retrieval_work["paths_omitted" if paths_only else "preview_omitted"] = 1
    res.pool = []
    res.history = {}
    if paths_only or not res.units or res.abstain:
        return
    spans = [
        CodeReadRange(
            path=u.path,
            start_line=u.start_line,
            end_line=min(u.start_line + _MAX_LINES - 1, u.end_line),
            status="not_indexed",
        )
        for u in res.units
    ]
    extents = {
        u.path: (u.end_line, res.preview_revisions.get((u.unit_id, u.pointer))) for u in res.units
    }
    if not await _verify(repo, org, ns, spans, extents, res.budget, res.preview_reader):
        return
    # Give each file one line before spending any remaining tokens on its neighbours.
    windows = [_lines(span) for span in spans]
    for i in range(_MAX_LINES):
        for pos, lines in enumerate(windows):
            u, span = res.units[pos], spans[pos]
            if i >= len(lines):
                continue
            candidate = u.model_copy(
                update={
                    "body": u.body + lines[i],
                    "next": f"code.read expected_commit={span.indexed_commit}",
                    "granularity": "preview",
                    "elided": False,
                }
            )
            delta = estimate_unit_tokens(candidate) - estimate_unit_tokens(u)
            if not token_budget or res.tokens_returned + delta <= token_budget:
                res.units[pos] = candidate
                res.tokens_returned += delta
            else:
                # A cheaper later line cannot replace the start of this hit.
                windows[pos] = []
