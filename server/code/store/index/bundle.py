"""Statements behind a scope bundle (`code.read` with `prefix`): the live files under a
prefix, their declarations in one read per 200 files up to a row cap, and the
per-directory token counts a count reply gives. `code_files` and `code_symbols` are read
with FINAL; the prefix is matched raw with `startsWith`, as `code.files path_prefix`
matches it."""

from __future__ import annotations

from typing import Any

from server.code.domain.bundle import (
    ASTRAL_RE,
    DECLARED_ONLY_MIN_BYTES,
    ESCAPE,
    ESCAPES_SHORT_RE,
    ESCAPES_TO_TWO_RE,
    EXT_RE,
    HEADER_CHARS,
)
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.units import CHARS_PER_TOKEN, rate_table
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import SYMBOL_KEY, _batched, _hex
from server.core.final_reads import keyed_by_index

# Under the entry's indexed prefixes; none = the whole tree.
_INDEXED = (
    "(empty({indexed:Array(String)})"
    " OR arrayExists(p -> startsWith(path, p), {indexed:Array(String)}))"
)


class BundleReadsMixin(CodeRepoBase):
    """The scope bundle's reads."""

    async def files_under_prefix(
        self, org: str, ns: str, *, prefix: str, indexed: tuple[str, ...], limit: int
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """(files, totals): up to `limit` live source files under `prefix` in path order,
        and `scope_files` (every one) and `expected_output_files` (the reference fixtures
        beside them, which a bundle counts and leaves out)."""
        rows = await self._ch.query_all(
            f"""
            SELECT path, lang, size_bytes, loc, chunk_count, symbol_count, blob_sha,
                   countIf(lang != '{REFERENCE_LANG}') OVER () AS scope_files,
                   countIf(lang = '{REFERENCE_LANG}') OVER () AS expected_output_files
            FROM loom.code_files FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND startsWith(path, {{prefix:String}})
              AND tombstoned_at IS NULL
              AND {_INDEXED}
            ORDER BY lang = '{REFERENCE_LANG}', path
            LIMIT {{limit:UInt32}}
            """,
            {"org": org, "ns": ns, "prefix": prefix, "indexed": list(indexed), "limit": limit},
        )
        totals = {
            "scope_files": int(rows[0]["scope_files"]) if rows else 0,
            "expected_output_files": int(rows[0]["expected_output_files"]) if rows else 0,
        }
        files = [
            {
                "path": str(r["path"]),
                "size_bytes": int(r.get("size_bytes") or 0),
                "loc": int(r.get("loc") or 0),
                "chunk_count": int(r.get("chunk_count") or 0),
                "symbol_count": int(r.get("symbol_count") or 0),
                "blob_sha": _hex(r.get("blob_sha")),
            }
            for r in rows
            if r.get("lang") != REFERENCE_LANG
        ]
        return files, totals

    async def outline_rows_for_paths(
        self,
        org: str,
        ns: str,
        paths: list[str],
        *,
        kinds: tuple[str, ...],
        max_rows: int,
        with_revision: bool = False,
    ) -> tuple[dict[str, list[dict[str, Any]]], str]:
        """(rows by path, capped path): the live rows of `kinds` of many files, both tiers,
        each file's in source order (the caller collapses them with
        `collapse_outline_rows`), at most `max_rows` (at least 1) in all. One statement per
        200 paths, in path order, which reads their keys first (`keyed_by_index`), each
        limited to the rows still allowed. The one that returns them all names its last path
        as capped: its rows may be cut, and no later path is read. A declaration listing
        needs the revision of the span instead of the signature."""
        detail = "indexed_commit" if with_revision else "signature"
        out: dict[str, list[dict[str, Any]]] = {}
        left = max_rows
        where = (
            "org = {org:String} AND namespace = {ns:String} AND path IN {paths:Array(String)}"
            " AND kind IN {kinds:Array(String)} AND tombstoned_at IS NULL"
        )
        keyed = keyed_by_index("loom.code_symbols", SYMBOL_KEY, where)
        for piece in _batched(paths, 200):
            rows = await self._ch.query_all(
                f"""
                SELECT symbol_id, qualified_name, name, {detail}, path,
                       start_line, end_line, tier, kind
                FROM loom.code_symbols FINAL
                WHERE 1{keyed}
                ORDER BY path, start_line, end_line - start_line DESC, tier DESC
                LIMIT {{limit:UInt32}}
                """,
                {"org": org, "ns": ns, "paths": piece, "kinds": list(kinds), "limit": left},
                settings={"max_result_bytes": 2 << 20, "result_overflow_mode": "throw"}
                if with_revision
                else None,
            )
            for r in rows:
                if with_revision:
                    r["indexed_commit"] = _hex(r["indexed_commit"])
                out.setdefault(str(r["path"]), []).append(r)
            if rows and len(rows) == left:
                return out, str(rows[-1]["path"])
            left -= len(rows)
        return out, ""

    async def prefix_token_counts(
        self,
        org: str,
        ns: str,
        *,
        prefix: str,
        base: str,
        indexed: tuple[str, ...],
        max_file_bytes: int,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """(children, totals): the estimated tokens of every live source file under
        `prefix` whole, summed per child directory of `base` (`base` itself for the files
        directly in it), most tokens first, and `scope_files`, `scope_tokens`,
        `widest_path` (the longest path's `bundle.escaped_len`), `unreadable_files` (those
        a bundle does not read whole: no blob id, past `max_file_bytes`, a notebook, or
        declared without its text by `bundle.declared_only`) and `children_total` over all
        of them. A file costs `bundle.file_cost_estimate`, its rates and constants passed
        in, so the statement and the planner agree."""
        exts, rates = rate_table()
        rows = await self._ch.query_all(
            f"""
            SELECT child, files, tokens,
                   sum(files) OVER () AS scope_files,
                   sum(tokens) OVER () AS scope_tokens,
                   max(widest) OVER () AS widest_path,
                   sum(unreadable) OVER () AS unreadable_files,
                   count() OVER () AS children_total
            FROM (
                SELECT
                    if(position(rel, '/') > 0,
                       concat({{base:String}}, splitByChar('/', rel)[1], '/'),
                       {{base:String}}) AS child,
                    count() AS files,
                    sum(toUInt64(ceil(size_bytes * {{escape:Float64}}
                            / transform(lower(extract(path, {{ext_re:String}})),
                                        {{exts:Array(String)}}, {{rates:Array(Float64)}},
                                        {{default_rate:Float64}})))
                        + intDiv(lengthUTF8(path) + {{header_chars:UInt32}}, 4) + 1) AS tokens,
                    max(lengthUTF8(path) + countMatches(path, {{to_two:String}})
                        + 5 * (lengthUTF8(path) - countMatches(path, {{short:String}}))
                        + 6 * countMatches(path, {{astral:String}})) AS widest,
                    countIf(blob_sha = '' OR size_bytes > {{max_file_bytes:UInt64}}
                            OR endsWith(lower(path), '.ipynb')
                            OR (chunk_count = 0 AND symbol_count > 0
                                AND size_bytes >= {{declared_min:UInt32}})) AS unreadable
                FROM (
                    SELECT path, size_bytes, blob_sha, chunk_count, symbol_count,
                           substring(path, length({{base:String}}) + 1) AS rel
                    FROM loom.code_files FINAL
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND startsWith(path, {{prefix:String}})
                      AND tombstoned_at IS NULL
                      AND lang != '{REFERENCE_LANG}'
                      AND {_INDEXED}
                )
                GROUP BY child
            )
            ORDER BY tokens DESC, child
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "prefix": prefix,
                "base": base,
                "indexed": list(indexed),
                "escape": ESCAPE,
                "ext_re": EXT_RE,
                "exts": exts,
                "rates": rates,
                "default_rate": CHARS_PER_TOKEN["default"],
                "header_chars": HEADER_CHARS,
                "to_two": ESCAPES_TO_TWO_RE,
                "short": ESCAPES_SHORT_RE,
                "astral": ASTRAL_RE,
                "max_file_bytes": max_file_bytes,
                "declared_min": DECLARED_ONLY_MIN_BYTES,
                "limit": limit,
            },
        )
        totals = {
            key: int(rows[0][key]) if rows else 0
            for key in (
                "scope_files",
                "scope_tokens",
                "widest_path",
                "unreadable_files",
                "children_total",
            )
        }
        children = [
            {"dir": str(r["child"]), "files": int(r["files"]), "tokens": int(r["tokens"])}
            for r in rows
        ]
        return children, totals
