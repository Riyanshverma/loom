"""A bounded set of chunk locations, lexical postings and symbol names.

Only the candidate reads use these rows. Ranking, diversification, feedback and
verification against the indexed Git blobs still run for each question.
"""

from __future__ import annotations

import asyncio
import struct
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from server.code.store.index.preview_parts import Inventory
from server.core.ch import decision_reads
from server.core.repo_base import _CHClient

# What one prepared entry holds in the process. How many entries the process keeps is the
# cache's cap (`code.preview_index` in `process_cache_entries`). A repository past any of
# these bounds but `_MAX_NAMES` is not prepared, and its own reads answer in full.
_MAX_CHUNKS = 4096  # not a setting: chunk rows one entry holds
_MAX_TERMS = 32768  # not a setting: terms whose document frequency one entry holds
_MAX_POSTINGS = 240_000  # not a setting: postings one entry holds
# not a setting: bytes of chunk text, descriptions and lexemes one entry holds
_MAX_SOURCE = 6 * 1024 * 1024
# not a setting: symbol names one entry holds for the vote; past it the entry holds none,
# and the vote takes the repository's own read
_MAX_NAMES = 8192
Row = dict[str, Any]


@dataclass(frozen=True)
class Corpus:
    df: dict[str, int]
    total: int
    average: float


async def _corpus(ch: _CHClient, params: Row, state: Inventory) -> Corpus | None:
    if "code_term_df" in state.populated:
        snapshot = await ch.query_all(
            """
            SELECT term, df, avgdl FROM loom.code_term_df
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT {limit:UInt32}
            """,
            {**params, "limit": _MAX_TERMS + 1},
        )
        if len(snapshot) > _MAX_TERMS:
            return None
        for row in snapshot:
            if row["term"] == "":
                df = {r["term"]: int(r["df"]) for r in snapshot if r["term"]}
                return Corpus(df, int(row["df"]), float(row.get("avgdl") or 0))
    rows = await ch.query_all(
        """
        SELECT term, toUInt64(uniqExactMerge(df_state)) AS df FROM loom.code_term_freq
        WHERE org = {org:String} AND namespace = {ns:String}
        GROUP BY term LIMIT {limit:UInt32}
        """,
        {**params, "limit": _MAX_TERMS + 1},
    )
    if len(rows) > _MAX_TERMS:
        return None
    totals = await ch.query_one(
        """
        SELECT toUInt64(count()) AS n, toFloat64(avgOrDefault(token_count)) AS avgdl
        FROM loom.code_doc_stats FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        """,
        params,
    )
    if not totals:
        return None
    return Corpus({r["term"]: int(r["df"]) for r in rows}, int(totals["n"]), float(totals["avgdl"]))


def _float_weights(weights: list[float]) -> tuple[float, ...]:
    fmt = f"{len(weights)}f"
    return struct.unpack(fmt, struct.pack(fmt, *weights))


def _locations(row: Row) -> Row:
    return {k: v for k, v in row.items() if k not in ("content", "context_description")}


@dataclass(frozen=True)
class Candidates:
    corpus: Corpus
    chunks: list[Row]
    postings: dict[str, list[int]]
    names: frozenset[bytes] | None

    def lexical(
        self, tokens: list[str], idfs: list[float], pool: int, locations_only: bool
    ) -> list[Row]:
        scores: dict[int, float] = defaultdict(float)
        # The statement binds Float32 weights and sums them as Float64.
        for word, weight in zip(tokens, _float_weights(idfs), strict=True):
            for idx in self.postings.get(word, ()):
                scores[idx] += weight
        # Source order breaks ties, as in the scoped table read.
        best = sorted(scores, key=lambda idx: (-scores[idx], idx))[:pool]
        return [
            {
                **(_locations(self.chunks[i]) if locations_only else self.chunks[i]),
                "symbol_ids": list(self.chunks[i]["symbol_ids"]),
                "lex_score": scores[i],
            }
            for i in best
        ]


def _compile(rows: list[Row], corpus: Corpus, names: list[Row]) -> Candidates | None:
    postings: dict[str, list[int]] = defaultdict(list)
    count = size = 0
    for idx, row in enumerate(rows):
        lexemes = row.pop("lexemes")
        size += (
            len(row["content"].encode())
            + len(row["context_description"].encode())
            + len(lexemes.encode())
        )
        words = set(lexemes.split(" "))
        count += len(words)
        if count > _MAX_POSTINGS or size > _MAX_SOURCE:
            return None
        for word in words:
            postings[word].append(idx)
    # The vote is an ASCII byte substring search. The full symbol lookup still
    # resolves qualified names, compiler tiers and ambiguous declarations.
    indexed = (
        frozenset(r["name"].encode().lower() for r in names) if len(names) <= _MAX_NAMES else None
    )
    return Candidates(corpus, rows, dict(postings), indexed)


async def vote_names(ch: _CHClient, org: str, ns: str) -> list[Row]:
    with decision_reads():
        return await ch.query_all(
            """
            SELECT DISTINCT name FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "limit": _MAX_NAMES + 1},
        )


async def candidates(
    ch: _CHClient, org: str, ns: str, model: str, state: Inventory
) -> Candidates | None:
    params = {"org": org, "ns": ns}
    corpus = await _corpus(ch, params, state)
    if not corpus or not 0 < corpus.total <= _MAX_CHUNKS:
        return None
    rows = await ch.query_all(
        """
        SELECT chunk_id, path, scope, kind, start_line, end_line, content, context_description,
               symbol_ids, lexemes
        FROM loom.code_chunks FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND embedding_model = {model:String} AND tombstoned_at IS NULL
        ORDER BY path, start_line, chunk_id LIMIT {limit:UInt32}
        """,
        {**params, "model": model, "limit": _MAX_CHUNKS + 1},
    )
    if not rows or len(rows) > _MAX_CHUNKS:
        return None
    names = await vote_names(ch, org, ns)
    return await asyncio.to_thread(_compile, rows, corpus, names)
