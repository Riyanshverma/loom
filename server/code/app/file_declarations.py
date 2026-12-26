"""Declarations for a complete code.files listing at one published head."""

from __future__ import annotations

import re
from typing import Any

from starlette.exceptions import HTTPException

from server.auth import reach
from server.code.api.models_common import _safe_path
from server.code.api.models_grep import CodeFilesOutput
from server.code.app import file_links
from server.code.app.index.denylist import under_prefixes
from server.code.app.index.pr_overlay import TYPE_KINDS
from server.code.app.symbol.coverage import repair_state
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.units import reply_chars, text_block_chars
from server.code.store.index import CodeRepo
from server.code.store.index.symbols import FUNCTION_KINDS
from server.core.read_envelope import PAGE_MARGIN_CHARS, current_budget
from server.observability import degradations

# Bound both the raw rows of both tiers and the whole serialized file list. Past either, the
# listing answers its paths without declarations.
_MAX_ROWS = 8192  # not a setting: the outline rows of both tiers one listing reads
_MAX_BYTES = 2 << 20  # not a setting: the reply a listing with declarations may reach
_KINDS = FUNCTION_KINDS + TYPE_KINDS
_FIELDS = ("kind", "qualified_name", "name", "start_line", "end_line", "tier")
_COMMIT = re.compile("(?!0{40})[0-9a-f]{40}")
type Row = dict[str, Any]


async def generation(repo: CodeRepo, org: str, ns: str) -> int:
    """Include name-table repairs and compiler updates at the same head."""
    try:
        return await repo.state_generation(org, ns)
    except Exception as exc:  # noqa: BLE001 — optional declarations cannot prevent a file listing
        degradations.partial("code_index", "declarations_unread", exc)
        return 0


def _declarations(file: Row, rows: list[Row]) -> list[Row] | None:
    """Keep one span per declaration. A compiler can record only the first line
    of a body the parser measured. Conflicting body extents have no safe winner."""
    spans: dict[tuple[str, int], Row] = {}
    seen: set[tuple[str, int, str]] = set()
    for row in rows:
        start, end = row["start_line"], row["end_line"]
        if (
            row["path"] != file["path"]
            or row["indexed_commit"] != file["indexed_commit"]
            or not 1 <= start <= end <= file["loc"]
            or not row["qualified_name"]
            or not row["name"]
            or row["kind"] not in _KINDS
            or row["tier"] not in ("treesitter", "scip")
        ):
            return None
        key = row["qualified_name"], start
        # A preferred compiler row can hide two one-line parser overloads.
        identity = (*key, row["tier"])
        if identity in seen:
            return None
        seen.add(identity)
        old = spans.get(key)
        if old is not None:
            if (
                old["kind"] != row["kind"]
                or old["name"] != row["name"]
                or (start < min(old["end_line"], end) and old["end_line"] != end)
            ):
                return None
            if old["end_line"] > end or (old["end_line"] == end and old["tier"] == "scip"):
                continue
        spans[key] = {field: row[field] for field in _FIELDS}
    return list(spans.values())


async def _listing(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    before: int,
    *,
    include_links: bool,
) -> tuple[list[Row], str] | None:
    cfg = repo_for_namespace(org, ns)
    prefixes = cfg.path_prefixes if cfg else ()
    paths = [f["path"] for f in files]
    if any(not _safe_path(p) or "\0" in p or not under_prefixes(prefixes, p) for p in paths):
        return None
    rows, capped = await repo.outline_rows_for_paths(
        org, ns, paths, kinds=_KINDS, max_rows=_MAX_ROWS + 1, with_revision=True
    )
    if capped or not rows.keys() <= set(paths):
        return None
    compiler = [p for p, group in rows.items() if any(r["tier"] == "scip" for r in group)]
    if compiler and await repo.scip_stale_paths(org, ns, compiler):
        return None
    # An unchanged file can keep an earlier parsing commit when the repository advances.
    current = await repo.file_rows_for_paths(org, ns, paths)
    result = []
    for file in files:
        path = file["path"]
        live = current.get(path)
        if (
            not live
            or live["index_error"]
            or not _COMMIT.fullmatch(file["indexed_commit"])
            or live["indexed_commit"] != file["indexed_commit"]
            or live["loc"] != file["loc"]
        ):
            return None
        declarations = _declarations(file, rows.get(path, []))
        if declarations is None:
            return None
        result.append({**file, "declarations": declarations})
    if include_links:
        await file_links.attach(repo, org, ns, result, rows)
    head, gap = await repair_state(repo, org, ns, with_head=True)
    if gap or not _COMMIT.fullmatch(head) or before != await repo.state_generation(org, ns):
        return None
    return result, head


async def listing(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    before: int,
    *,
    include_links: bool,
) -> tuple[list[Row], str] | None:
    try:
        # A failed reference lookup does not affect the declaration reads.
        with degradations.unit():
            result = await _listing(repo, org, ns, files, before, include_links=include_links)
            return result if degradations.keepable() else None
    except (PermissionError, HTTPException):
        raise
    except Exception as exc:  # noqa: BLE001 — a failed declaration read leaves the paths available
        degradations.partial("code_index", "declarations_unread", exc)
        return None


def complete(out: CodeFilesOutput, head: str) -> bool:
    """Leave the listing alone if the transport would have to cut its declarations."""
    if (
        out.as_of.get("commit") != head
        or out.as_of.get("status") != "fresh"
        or out.as_of.get("stale") is not False
        or out.as_of.get("failing_tiers")
    ):
        return False
    budget = current_budget()
    payload = out.model_dump(mode="json")
    # The transport echoes the bound audience after the handler returns.
    payload.update(reach.sent_argument())
    if reply_chars(payload) > _MAX_BYTES:
        return False
    if budget.chars is None:
        return True
    # MCP can add a mentor hint after the handler returns.
    margin = PAGE_MARGIN_CHARS if budget.fences_copied_text else 0
    return text_block_chars(budget.as_sent(payload), budget) + margin <= budget.chars
