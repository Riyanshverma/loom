"""Cross-file calls and inheritance witnessed by the parser in one declaration listing.

Links are positive observations. An absent link cannot rule out a dependency.
"""

from __future__ import annotations

import asyncio
import time
from itertools import batched
from typing import Any, NamedTuple

from starlette.exceptions import HTTPException

from server.code.app.index.pr_overlay import TYPE_KINDS
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.resolve import _indexed_commit
from server.code.domain.index.test_gate import is_test_path
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.core import ch
from server.embedding.embedder import served_model_label
from server.observability import degradations
from server.settings import settings

_BATCHES = 4  # not a setting: batches per read, including retries
_MAX_SYMBOLS = _BATCHES * EDGE_READ_IDS_MAX
_MAX_SITES = 4096  # not a setting: total rows across both tiers, before deduplication
_SECONDS = 0.1  # not a setting: the optional reads share this deadline
type Row = dict[str, Any]
type Link = tuple[int, int, int, str]


class _Node(NamedTuple):
    file: int
    declaration: int
    row: Row


def _nodes(files: list[Row], rows: dict[str, list[Row]]) -> dict[str, _Node]:
    nodes: dict[str, _Node] = {}
    seen: set[str] = set()
    for i, file in enumerate(files):
        test = is_test_path(file["path"])
        positions = {
            (r["qualified_name"], r["start_line"]): j
            for j, r in enumerate(file["declarations"])
            if r["tier"] == "treesitter"
        }
        for row in rows.get(file["path"], ()):
            if row["tier"] != "treesitter":
                continue
            # A compiler row may have replaced another parser owner of the same ID.
            sid = row.get("symbol_id")
            if not sid or sid in seen:
                return {}
            seen.add(sid)
            j = positions.get((row["qualified_name"], row["start_line"]))
            if j is not None and not test:
                nodes[sid] = _Node(i, j, row)
    return nodes


async def _verified_owners(
    repo: CodeRepo, org: str, ns: str, nodes: dict[str, _Node], endpoints: set[str]
) -> set[str]:
    # Look beyond the symbol table even for a full listing. Two platform
    # files can share a declaration ID, leaving only one row in that table.
    model = served_model_label(settings.embedding_model)
    verified: set[str] = set()
    for ids in batched(sorted(endpoints), EDGE_READ_IDS_MAX):
        rows = await repo.chunk_tag_owners(org, ns, list(ids), model)
        # Local functions can be part of an outer chunk with no separate
        # tag. Keep unrelated pairs that have both witnesses.
        present = {r["symbol_id"] for r in rows}
        if len(rows) != len(present) or not present.issubset(ids):
            return set()
        for row in rows:
            expected = nodes[row["symbol_id"]].row
            if (
                row["path"] != expected["path"]
                or _indexed_commit(row["indexed_commit"]) != expected["indexed_commit"]
            ):
                return set()
        verified.update(present)
    return verified


async def _read(
    repo: CodeRepo, org: str, ns: str, nodes: dict[str, _Node]
) -> dict[int, set[Link]] | None:
    observations: set[tuple[str, str, str]] = set()
    disputed: set[str] = set()
    remaining = _MAX_SITES
    for ids in batched(nodes, EDGE_READ_IDS_MAX):
        edges = await repo.edges_for_symbols(
            org,
            ns,
            list(ids),
            direction="callees",
            edge_kinds=["calls", "inherits"],
            with_revision=True,
            min_confidence=0.9,
            limit=remaining + 1,
        )
        remaining -= len(edges)
        if remaining < 0:
            return None
        for edge in edges:
            kind = edge["edge_kind"]
            if (
                edge["tier"] != "treesitter"
                or edge.get("resolved", True) is not True
                or kind not in ("calls", "inherits")
                # The store returns Float32 grades. A repo-wide bare name scores 0.6.
                or round(edge["confidence"], 6) not in (0.9, 1.0)
            ):
                continue
            source = nodes[edge["from_symbol_id"]]
            target = nodes.get(edge["to_symbol_id"])
            if not target or source.file == target.file:
                continue
            owner = source.row
            # Class initializers can contain real calls without a method as their owner.
            if kind == "calls" and owner["kind"] not in ("function", "method", "fixture"):
                continue
            if (
                edge["path"] != owner["path"]
                or (
                    kind == "inherits"
                    and (
                        owner["kind"] not in ("class", "struct", "interface")
                        or target.row["kind"] not in TYPE_KINDS
                    )
                )
                or edge["from_qualified_name"] != owner["qualified_name"]
                or edge["to_qualified_name"] != target.row["qualified_name"]
                or _indexed_commit(edge["indexed_commit"]) != owner["indexed_commit"]
            ):
                return None
            if not owner["start_line"] <= edge["line"] <= owner["end_line"]:
                # A decorator or second definition can share this ID. Trust neither direction.
                disputed.add(edge["from_symbol_id"])
            else:
                observations.add((edge["from_symbol_id"], edge["to_symbol_id"], kind))
    endpoints = {sid for a, b, _ in observations for sid in (a, b)} - disputed
    verified = await _verified_owners(repo, org, ns, nodes, endpoints) if endpoints else set()
    links: dict[int, set[Link]] = {}
    for caller, callee, kind in observations:
        if caller not in verified or callee not in verified:
            continue
        source, target = nodes[caller], nodes[callee]
        links.setdefault(source.file, set()).add(
            (source.declaration, target.file, target.declaration, kind)
        )
    if (disputed or observations) and not links:
        return None
    return links


async def attach(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    rows: dict[str, list[Row]],
) -> None:
    if len(rows) < 2:
        return
    remaining = _BATCHES * 2
    deadline = time.monotonic() + _SECONDS

    def charge() -> None:
        nonlocal remaining
        if not remaining or time.monotonic() >= deadline:
            raise TimeoutError
        remaining -= 1

    with code_span("files.links") as span:
        nodes = _nodes(files, rows)
        if len(nodes) > _MAX_SYMBOLS or len({n.file for n in nodes.values()}) < 2:
            return
        try:
            with (
                degradations.scoped(),
                ch.stops_when_cut(),
                ch.sequential_reads(),
                ch.checked_read_attempts(charge),
                ch.statement_timeout(_SECONDS),
                ch.statement_ceilings(
                    max_rows_to_read=250_000,
                    max_bytes_to_read=32 << 20,
                    max_result_rows=_MAX_SITES + 1,
                    max_result_bytes=2 << 20,
                    max_memory_usage=64 << 20,
                ),
            ):
                async with asyncio.timeout(deadline - time.monotonic()):
                    links = await _read(repo, org, ns, nodes)
                if links is None or not degradations.keepable() or time.monotonic() >= deadline:
                    span_attrs(span, route="withheld")
                    return
        except (PermissionError, HTTPException):
            raise
        except Exception:  # noqa: BLE001 — an unavailable graph leaves the declarations intact
            span_attrs(span, route="unavailable")
            return
        for i, file in enumerate(files):
            file["links"] = [list(link) for link in sorted(links.get(i, ()))]
        span_attrs(span, results=sum(map(len, links.values())))
