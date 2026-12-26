"""The legs of code.search: lexical and vector reads over chunks and file
cards, the shortlist-then-exact rerank, the corpus statistics the lexical
scorer reads, and the outcome signals that feed ranking back.
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Any

from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.idents import whole_literal_pattern
from server.code.domain.index.grep_plan import GREP_FINAL_SETTINGS, any_literal_guard
from server.code.domain.index.test_gate import TEST_PATH_PATTERN
from server.code.domain.search_scope import SearchScope
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _gather_batched, _scope_sql, skip_tests_sql
from server.code.store.index.symbol_rank import SYMBOL_NOISE_PATH_RE
from server.core.datetimes import naive_utc_now as _now
from server.core.repo_base import query_all_sliced
from server.core.vectors.index import class_index
from server.core.vectors.index.classes import BASES

# Sent, not left to the server's defaults (`lexical_search_chunks` says why).
_LEXICAL_INDEX_SETTINGS = {
    "query_plan_direct_read_from_text_index": 1,  # answer the lookups from the index
    "use_skip_indexes_if_final": 1,  # FINAL reads no skip index without it
    "use_skip_indexes_if_final_exact_mode": 1,  # FINAL sees every version of a kept key
}


def _nearest_first(rows: list[dict[str, Any]], *keys: str) -> list[dict[str, Any]]:
    """`rows` nearest first, rows at one distance in `keys` order: the statement that
    read them may sort on the distance alone. A distance that is not a number (to an
    all-zero stored vector) comes last, as ClickHouse sorts it."""

    def order(r: dict[str, Any]) -> tuple[Any, ...]:
        unknown = math.isnan(r["distance"])
        return (unknown, 0.0 if unknown else r["distance"], *(r[k] for k in keys))

    return sorted(rows, key=order)


def _function_chunks(model: str) -> str:
    """FROM and WHERE of the live, embedded function chunks `code.calibrate` reads."""
    from server.core.vectors.code_tables import code_vector_table

    return f"""
        FROM {code_vector_table(model)} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND embedding_model = {{model:String}} AND embedding_dim > 0
          AND tombstoned_at IS NULL AND kind = 'function' AND context_text != ''
    """


class SearchMixin(CodeRepoBase):
    """code.search legs, corpus statistics and outcome signals."""

    async def lexical_search_chunks(
        self,
        org: str,
        ns: str,
        model: str,
        tokens: list[str],
        idfs: list[float],
        *,
        path_prefix: str = "",
        pool: int = 200,
        scope: SearchScope | None = None,
        locations_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Lexical leg over app-tokenized lexemes: the idf-weighted sum of the query tokens
        a chunk's lexemes hold whole. tf is 0 or 1 (the writer stores each token once), so a
        long chunk wins by covering more query subtokens and pays nothing for its length.
        idfs are app-computed from the corpus-stat MVs and bound positionally (memory-plane
        convention); each is positive (`bm25.idf`), so every row that holds a token scores
        above zero.

        Each token is one whole-token lookup in the text index on `lexemes`, which splits on
        the spaces the writer joins tokens with, so an underscore identifier is one token.
        The lookups sit in the WHERE, where ClickHouse answers them from the index alone,
        and the score reuses their answers: the statement reads the `lexemes` column of no
        part that carries the index. The statement sets that direct read on
        (`_LEXICAL_INDEX_SETTINGS`), with `use_skip_indexes_if_final`, without which FINAL
        reads no index, and `use_skip_indexes_if_final_exact_mode`: for each range the index
        keeps, ClickHouse also reads the other parts' rows of the same keys, so FINAL keeps
        each key's newest version and the lookups decide on it. A key's versions can hold
        different `lexemes` (a chunk restored after a tombstone is written again with fresh
        ones), and without it a part holding only a newer version that matches no token
        would be skipped, and FINAL would keep an older one that does. A lookup names no
        tokenizer: in the WHERE it takes the index's, on a part written before the index
        too, and ClickHouse 26.8 reads from the index only a lookup that names none.

        Rows with one score come in file order, the earlier lines first
        (`path, start_line, chunk_id`). A short query's rows tie by the
        thousand, ClickHouse returns equal rows in the order it read them,
        which changes with the parts that hold them, and the rank decides
        the pool and the vote. `(path, chunk_id)` is the table's key under
        the identity columns, so no two rows are left equal.

        `scope` adds the pattern / path predicates to the plain WHERE after
        the identity keys; unset, the statement is unchanged byte for byte.
        """
        if not tokens:
            return []
        # One parameter per token: ClickHouse answers a lookup from the index only when its
        # token is a constant, and an array element in a lambda is not one. Every lookup of
        # the score is also in the WHERE, which gives it the index's tokenizer: on 26.8 and
        # 26.9 a lookup in the select list alone splits on every non-alphanumeric character.
        lookups = [f"hasAnyTokens(lexemes, [{{tok{i}:String}}])" for i in range(len(tokens))]
        score = " + ".join(
            f"toFloat64({{idf{i}:Float32}}) * {lookup}" for i, lookup in enumerate(lookups)
        )
        token_params = {f"tok{i}": tok for i, tok in enumerate(tokens)}
        idf_params = {f"idf{i}": idf for i, idf in enumerate(idfs)}
        payload = "symbol_ids" if locations_only else "content, symbol_ids, context_description"
        where_prefix = "AND startsWith(path, {prefix:String})" if path_prefix else ""
        scope_sql, scope_params = _scope_sql(scope)
        return await self._ch.query_all(
            f"""
            SELECT chunk_id, path, scope, kind, start_line, end_line,
                   {payload},
                   {score} AS lex_score
            FROM loom.code_chunks FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
              AND ({" OR ".join(lookups)})
              {where_prefix}
              {scope_sql}
            ORDER BY lex_score DESC, path, start_line, chunk_id
            LIMIT {{pool:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                "pool": pool,
                **token_params,
                **idf_params,
                **({"prefix": path_prefix} if path_prefix else {}),
                **scope_params,
            },
            settings=_LEXICAL_INDEX_SETTINGS,
        )

    async def lexical_candidate_counts(
        self,
        org: str,
        namespaces: list[str],
        model: str,
        tokens: list[str],
        *,
        path_prefix: str = "",
        scope: SearchScope | None = None,
        cap: int = 200,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        """How many chunks of each of `namespaces` hold one of `tokens` whole, at most `cap`
        each: the lexical leg's candidates there, as `lexical_search_chunks` admits them,
        with no score. What an audience withheld from a search is counted with it, in one
        statement that answers the tokens from the text index (`_LEXICAL_INDEX_SETTINGS`,
        added to `settings`) and reads `namespace`, plus `path` and `content` when the
        search narrows by path or pattern, and sorts nothing. The parameters are this
        statement's own."""
        if not tokens or not namespaces:
            return {}
        where_prefix = "AND startsWith(path, {wh_prefix:String})" if path_prefix else ""
        scope_sql, scope_params = _scope_sql(scope)
        rows = await self._ch.query_all(
            f"""
            SELECT namespace, count() AS n FROM (
                SELECT namespace FROM loom.code_chunks FINAL
                WHERE org = {{org:String}} AND namespace IN {{wh_ns:Array(String)}}
                  AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
                  AND hasAnyTokens(lexemes, {{wh_tokens:Array(String)}})
                  {where_prefix}
                  {scope_sql}
                LIMIT {{wh_cap:UInt32}} BY namespace)
            GROUP BY namespace
            """,
            {
                "org": org,
                "wh_ns": namespaces,
                "model": model,
                "wh_tokens": tokens,
                "wh_cap": cap,
                **({"wh_prefix": path_prefix} if path_prefix else {}),
                **scope_params,
            },
            settings={**(settings or {}), **_LEXICAL_INDEX_SETTINGS},
        )
        return {str(r["namespace"]): int(r["n"]) for r in rows}

    async def definition_chunks(
        self,
        org: str,
        ns: str,
        model: str,
        definitions: list[tuple[str, str]],
        *,
        scope: SearchScope | None = None,
    ) -> list[dict[str, Any]]:
        """The chunk each `(path, qualified name)` definition starts in, in the shape
        `unit_from_chunk` reads. A chunk's `scope` is the qualified name of the function
        or class it holds, the key the symbol table shares with it. A keyed read of the
        definitions' files; `scope` adds a constrained search's predicates, so a
        definition outside them is not returned. The path list and the name list are
        matched apart, so a name defined in another listed file comes back too; the
        caller keeps the pairs it asked for."""
        if not definitions:
            return []
        scope_sql, scope_params = _scope_sql(scope)
        rows: list[dict[str, Any]] = await self._ch.query_all(
            f"""
            SELECT chunk_id, path, scope, kind, start_line, end_line,
                   content, symbol_ids, context_description
            FROM loom.code_chunks FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
              AND path IN {{paths:Array(String)}}
              AND scope IN {{names:Array(String)}}
              AND kind IN ('function', 'class_skeleton')
              {scope_sql}
            ORDER BY path, scope, start_line, chunk_id
            LIMIT 1 BY path, scope
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                "paths": sorted({path for path, _ in definitions}),
                "names": sorted({name for _, name in definitions}),
                **scope_params,
            },
        )
        return rows

    async def function_chunks_in_files(
        self,
        org: str,
        ns: str,
        model: str,
        paths: list[str],
        names: list[str],
        *,
        limit: int,
        scope: SearchScope | None = None,
    ) -> list[dict[str, Any]]:
        """At most `limit` chunks of the functions in `paths` whose own name is one of `names`, in
        the shape `unit_from_chunk` reads, a function's chunks in line order. A stack
        frame prints a file and a bare function name, so the name is matched on the
        last part of a chunk's `scope` and the caller picks the file and the class. A
        keyed read of the listed files, as many at a time as one parameter carries, the
        rows in path order as one statement returns them; `scope` adds a constrained
        search's predicates."""
        if not paths or not names:
            return []
        scope_sql, scope_params = _scope_sql(scope)
        wanted = sorted(set(paths))

        async def read(batch: list[str]) -> list[dict[str, Any]]:
            return await self._ch.query_all(
                f"""
                SELECT chunk_id, path, scope, kind, start_line, end_line,
                       content, symbol_ids, context_description
                FROM loom.code_chunks FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
                  AND path IN {{paths:Array(String)}}
                  AND kind = 'function'
                  AND arrayElement(splitByString('::', scope), -1) IN {{names:Array(String)}}
                  {scope_sql}
                ORDER BY path, scope, start_line, chunk_id
                LIMIT {{limit:UInt32}}
                """,
                {
                    "org": org,
                    "ns": ns,
                    "model": model,
                    "paths": batch,
                    "names": sorted(set(names)),
                    "limit": limit,
                    **scope_params,
                },
            )

        # cut by bytes alone: the caller bounds how many paths it lists
        reads = await _gather_batched(wanted, len(wanted), read)
        return [row for rows in reads for row in rows][:limit]

    async def literal_function_chunks(
        self,
        org: str,
        ns: str,
        model: str,
        literals: list[str],
        *,
        per_literal: int,
        path_prefix: str = "",
        scope: SearchScope | None = None,
    ) -> list[dict[str, Any]]:
        """The function chunks whose content holds one of `literals` as a whole token
        (`whole_literal_pattern`), at most `per_literal` for each, in the shape
        `unit_from_chunk` reads with the `literal` a row holds: one row for each
        literal of a chunk that holds several. A literal's rows come in path order, a
        function's chunks in line order. Test and vendored paths (`SYMBOL_NOISE_PATH_RE`)
        are left out, so they take none of a literal's rows: a test that asserts on a
        message id is not where it is emitted.

        One read through the n-gram index: the guard is the OR of the literals' plans
        and the pattern decides, as for a grep. A literal the index has no n-gram for
        (under three bytes), or more literals than one guard carries, would scan the
        namespace, so the read answers nothing. No key selects the chunks: the read
        costs what the chunks that hold a literal's n-grams cost, and its caller
        bounds its time."""
        guard, guard_params = any_literal_guard(literals, prefix="lit")
        if not guard:
            return []
        where_prefix = "AND startsWith(path, {prefix:String})" if path_prefix else ""
        scope_sql, scope_params = _scope_sql(scope)
        rows: list[dict[str, Any]] = await self._ch.query_all(
            f"""
            SELECT {{literals:Array(String)}}[held] AS literal, chunk_id, path, scope, kind,
                   start_line, end_line, content, symbol_ids, context_description
            FROM loom.code_chunks FINAL
            ARRAY JOIN arrayFilter(
                i -> match(content, {{patterns:Array(String)}}[i]),
                arrayEnumerate({{patterns:Array(String)}})
            ) AS held
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
              AND kind = 'function'
              AND {guard}
              AND NOT match(path, {{noise:String}})
              {where_prefix}
              {scope_sql}
            ORDER BY held, path, scope, start_line, chunk_id
            LIMIT {{per_literal:UInt32}} BY held
            {GREP_FINAL_SETTINGS}
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                "literals": literals,
                "patterns": [whole_literal_pattern(literal) for literal in literals],
                "noise": SYMBOL_NOISE_PATH_RE,
                "per_literal": per_literal,
                **guard_params,
                **({"prefix": path_prefix} if path_prefix else {}),
                **scope_params,
            },
        )
        return rows

    async def vector_search_cards(
        self,
        org: str,
        ns: str,
        model: str,
        query_vec: list[float],
        *,
        path_prefix: str = "",
        pool: int = 15,
        skip_tests: bool = False,
    ) -> list[dict[str, Any]]:
        """The file cards nearest the query — one row per file (`scope_path`,
        `summary`, `pagerank`, `distance`) from the weekly
        cards (loom.code_summaries), the same bare-distance shape as the
        chunk leg so a coded column turns the scan codes-first unchanged.
        Only rows that carry a summary vote: a structural placeholder row
        (embedded before any card was written) has nothing to say about the
        file. A
        namespace with no cards returns [] and the leg contributes nothing."""
        from server.core.vectors.search_settings import vector_search_settings
        from server.settings import settings

        where_prefix = "AND startsWith(scope_path, {prefix:String})" if path_prefix else ""
        if skip_tests:
            # Source files only — two thirds of the ClickHouse
            # cards are tests, and for a behaviour question they are the nearest
            where_prefix += skip_tests_sql("scope_path")
        base = BASES["code_summaries"]

        async def card_rows(
            keys: list[Any] | None, limit: int, *, codes: bool
        ) -> list[dict[str, Any]]:
            keyed = f"AND {base.key_restriction}" if keys is not None else ""
            # The cards' codes shortlist needs x10 — on 202 real code questions over
            # 49k live cards, rabitq at x3 kept recall@15 0.994 (188/202 identical),
            # x10 1.000.
            # Inert until loom.code_summaries carries the codec.
            fragment = vector_search_settings(
                limit=limit,
                table="loom.code_summaries",
                fetch_multiplier=float(settings.code_search_cards_fetch_multiplier),
                quantized=None if codes else False,
            )
            return await self._ch.query_all(
                f"""
                SELECT scope_path AS path, summary, pagerank,
                       cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
                FROM loom.code_summaries FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND embedding_model = {{model:String}} AND scope_type = 'file'
                  AND embedding_dim > 0 AND tombstoned_at IS NULL AND summary != ''
                  {where_prefix}
                  {keyed}
                ORDER BY distance ASC
                LIMIT {{pool:UInt32}}
                {fragment}
                """,
                {
                    "org": org,
                    "ns": ns,
                    "model": model,
                    "q": query_vec,
                    "pool": limit,
                    **({"prefix": path_prefix} if path_prefix else {}),
                    **({"ck": keys} if keys is not None else {}),
                },
            )

        rows = await class_index.nearest(
            "code_summaries",
            org,
            ns,
            model=model,
            vector=query_vec,
            limit=pool,
            run=card_rows,
            filtered=bool(path_prefix) or skip_tests,
            ch=self._ch,
        )
        return _nearest_first(rows, "path")

    async def calibration_units(
        self, org: str, ns: str, model: str, *, limit: int
    ) -> list[dict[str, Any]]:
        """`code.calibrate`'s documented units: the live opening chunk of up to `limit` source
        functions that have a doc comment, each with that comment and the function's name,
        in a hash order of their ids, so a rerun on an unchanged index reads the same
        rows. The chunks are read in slices of ids that each fit one HTTP form field."""
        # Test files are dropped before the limit, so they cannot use up the budget.
        docs = await self._ch.query_all(
            """
            SELECT symbol_id, name, doc_comment AS doc
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND kind = 'function' AND doc_comment != '' AND tombstoned_at IS NULL
              AND tier = 'treesitter' AND NOT match(path, {test_path_pattern:String})
            ORDER BY cityHash64(symbol_id)
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "limit": limit, "test_path_pattern": TEST_PATH_PATTERN},
        )
        doc_of = {str(r["symbol_id"]): (str(r["doc"]), str(r["name"])) for r in docs}
        # At the 1,000-probe ceiling the ids fill ~180 KB, over the server's 128 KiB form
        # field: read them a slice at a time and merge on the one draw order.
        rows = await query_all_sliced(
            self._ch,
            f"""
            SELECT path, context_text, doc_lines,
                   symbol_ids[1] AS symbol_id, cityHash64(chunk_id) AS draw
            {_function_chunks(model)}
              AND symbol_ids[1] IN {{ids:Array(String)}}
              AND NOT arrayExists(prefix -> startsWith(content, prefix),
                                  {{continuation_prefixes:Array(String)}})
            ORDER BY symbol_id, start_line, chunk_id
            LIMIT 1 BY symbol_id
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                "ids": list(doc_of),
                "continuation_prefixes": list(continuation_prefixes()),
            },
            "ids",
        )
        rows.sort(key=lambda r: (int(r["draw"]), str(r["symbol_id"])))
        return [
            {
                "path": r["path"],
                "context_text": r["context_text"],
                "doc": doc_of[str(r["symbol_id"])][0],
                "name": doc_of[str(r["symbol_id"])][1],
                "doc_lines": tuple(int(n) for n in (r.get("doc_lines") or ())),
            }
            for r in rows
        ]

    async def calibration_pool(
        self, org: str, ns: str, model: str, *, limit: int
    ) -> list[dict[str, Any]]:
        """`code.calibrate`'s distractor pool: up to `limit` live function chunks,
        documented or not, in a hash order of their ids."""
        rows = await self._ch.query_all(
            f"""
            SELECT path, context_text {_function_chunks(model)}
            ORDER BY cityHash64(chunk_id)
            LIMIT {{limit:UInt32}}
            """,
            {"org": org, "ns": ns, "model": model, "limit": limit},
        )
        return [{"path": r["path"], "context_text": r["context_text"]} for r in rows]

    async def vector_search_chunks(
        self,
        org: str,
        ns: str,
        model: str,
        query_vec: list[float],
        *,
        path_prefix: str = "",
        pool: int = 200,
        scope: SearchScope | None = None,
        locations_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Brute-force cosine leg in the exact shape CH's vector rewrite
        needs (bare distance, single ASC sort, no GROUP BY) so a coded
        column turns it codes-first unchanged.

        Carries `vector_search_settings()` like every memory-plane vector
        read: with the `Quantized('rabitq')` codec on `code_chunks.embedding`
        the scan becomes codes-first plus a full-precision rescore of LIMIT x
        multiplier candidates — 254 -> 120 ms p50 and 2,034 -> 959 MB read at
        recall@200 0.999; without the codec, a no-op."""
        from server.core.vectors.code_tables import DEFAULT_TABLE, code_vector_table
        from server.core.vectors.search_settings import vector_search_settings

        payload = "symbol_ids" if locations_only else "content, symbol_ids, context_description"
        where_prefix = "AND startsWith(path, {prefix:String})" if path_prefix else ""
        # The pattern / path predicates sit in the plain WHERE (PREWHERE is
        # banned here); the scan then reads
        # `embedding` only for granules holding a match.
        scope_sql, scope_params = _scope_sql(scope)
        # A second model's rows live in the table its label
        # maps to (the coded column is one width per table); the served
        # label resolves to loom.code_chunks.
        table = code_vector_table(model)
        base = BASES["code_chunks"]

        async def chunk_rows(
            keys: list[Any] | None, limit: int, *, codes: bool
        ) -> list[dict[str, Any]]:
            keyed = f"AND {base.key_restriction}" if keys is not None else ""
            fragment = vector_search_settings(
                limit=limit, table=table, quantized=None if codes else False
            )
            return await self._ch.query_all(
                f"""
                SELECT chunk_id, path, scope, kind, start_line, end_line,
                       {payload},
                       cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
                FROM {table} FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND embedding_model = {{model:String}} AND embedding_dim > 0
                  AND tombstoned_at IS NULL
                  {where_prefix}
                  {scope_sql}
                  {keyed}
                ORDER BY distance ASC
                LIMIT {{pool:UInt32}}
                {fragment}
                """,
                {
                    "org": org,
                    "ns": ns,
                    "model": model,
                    "q": query_vec,
                    "pool": limit,
                    **({"prefix": path_prefix} if path_prefix else {}),
                    **scope_params,
                    **({"ck": keys} if keys is not None else {}),
                },
            )

        if table != DEFAULT_TABLE:
            # A second width's table has no graph of its own: its scan serves.
            rows = await chunk_rows(None, pool, codes=True)
        else:
            rows = await class_index.nearest(
                "code_chunks",
                org,
                ns,
                model=model,
                vector=query_vec,
                limit=pool,
                run=chunk_rows,
                filtered=bool(path_prefix) or bool(scope_sql),
                ch=self._ch,
            )
        return _nearest_first(rows, "path", "start_line", "chunk_id")

    async def vector_shortlist_ids(
        self,
        org: str,
        ns: str,
        model: str,
        query_vec: list[float],
        *,
        n: int = 1000,
        path_prefix: str = "",
        scope: SearchScope | None = None,
    ) -> list[dict[str, Any]]:
        """Stage 1 of shortlist-then-exact: the second model's top-`n`
        `(chunk_id, path, distance)` under
        its own label and table — key columns and the distance only, no
        bodies, so the read is the small vector column plus the key."""
        from server.core.vectors.code_tables import code_vector_table
        from server.core.vectors.search_settings import vector_search_settings

        where_prefix = "AND startsWith(path, {prefix:String})" if path_prefix else ""
        scope_sql, scope_params = _scope_sql(scope)
        table = code_vector_table(model)
        return await self._ch.query_all(
            f"""
            SELECT chunk_id, path,
                   cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
            FROM {table} FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND embedding_model = {{model:String}} AND embedding_dim > 0
              AND tombstoned_at IS NULL
              {where_prefix}
              {scope_sql}
            ORDER BY distance ASC
            LIMIT {{n:UInt32}}
            {vector_search_settings(limit=n, table=table)}
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                "q": query_vec,
                "n": n,
                **({"prefix": path_prefix} if path_prefix else {}),
                **scope_params,
            },
        )

    async def exact_rerank_by_ids(
        self,
        org: str,
        ns: str,
        model: str,
        query_vec: list[float],
        keys: list[tuple[str, str]],
        *,
        pool: int = 200,
    ) -> list[dict[str, Any]]:
        """Stage 2 of shortlist-then-exact: exact cosine on the served
        model's vectors for the shortlisted `(path, chunk_id)` keys only. Two
        plain keyed reads beside each other, no FINAL (FINAL on the wide
        table reads 396 MiB for 200 keys where the plain read reads 92 MiB in
        a third of the time): the
        vector read ranks each keyed row's newest embedded version, and a
        key-only read names the keys whose newest version is a tombstone.
        Versions of a key can carry different vectors — a re-describe
        re-embeds `context_text` under an unchanged content hash — so the
        newest version is picked before ranking (`LIMIT 1 BY` the key ordered
        by version); ranking every version would let a stale vector outrank
        the served one until a merge collapsed them.
        The client keeps one row per key, drops the tombstoned ones and the
        rows the two IN lists admit beyond the asked keys, and returns the
        vector leg's unit columns in distance order, chunks at one distance in
        file order, `pool` rows at most."""
        if not keys:
            return []
        uniq = sorted({(str(p), str(c)) for p, c in keys})
        params = {
            "org": org,
            "ns": ns,
            "model": model,
            "q": query_vec,
            "paths": sorted({p for p, _ in uniq}),
            "ids": sorted({c for _, c in uniq}),
            "lim": max(int(pool), len(uniq)) * 8,
        }
        ident = """org = {org:String} AND namespace = {ns:String}
              AND embedding_model = {model:String}
              AND path IN {paths:Array(String)} AND chunk_id IN {ids:Array(UUID)}"""
        rows, tombs = await asyncio.gather(
            self._ch.query_all(
                f"""
                SELECT chunk_id, path, scope, kind, start_line, end_line,
                       content, symbol_ids, context_description, distance
                FROM (
                    SELECT chunk_id, path, scope, kind, start_line, end_line,
                           content, symbol_ids, context_description,
                           cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
                    FROM loom.code_chunks
                    WHERE {ident}
                      AND embedding_dim > 0
                    ORDER BY version DESC
                    LIMIT 1 BY path, chunk_id
                )
                ORDER BY distance ASC, path, start_line, chunk_id
                LIMIT {{lim:UInt32}}
                """,
                params,
            ),
            self._ch.query_all(
                f"""
                SELECT path, chunk_id, argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_chunks
                WHERE {ident}
                GROUP BY path, chunk_id
                HAVING is_live = 1
                """,
                params,
            ),
        )
        # the keys whose newest version is live (the null-safe idiom: a
        # re-inserted key reads live, not its old tombstone)
        live = {(str(r["path"]), str(r["chunk_id"])) for r in tombs} & set(uniq)
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for r in rows:
            key = (str(r["path"]), str(r["chunk_id"]))
            if key in seen or key not in live:
                continue
            seen.add(key)
            out.append(r)
            if len(out) >= pool:
                break
        return out

    async def scope_file_count(
        self,
        org: str,
        ns: str,
        model: str,
        scope: SearchScope,
        *,
        path_prefix: str = "",
    ) -> int:
        """Distinct files the scope's predicates admit under the identity
        keys — the pre-count behind `code_search_pattern_max_files`. Reads
        `content` for every granule under the
        prefix and nothing else; an over-cap pattern is refused on this
        number before either leg scans."""
        where_prefix = "AND startsWith(path, {prefix:String})" if path_prefix else ""
        scope_sql, scope_params = _scope_sql(scope)
        row = await self._ch.query_one(
            f"""
            SELECT uniqExact(path) AS n
            FROM loom.code_chunks FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND embedding_model = {{model:String}} AND tombstoned_at IS NULL
              {where_prefix}
              {scope_sql}
            {GREP_FINAL_SETTINGS}
            """,
            {
                "org": org,
                "ns": ns,
                "model": model,
                **({"prefix": path_prefix} if path_prefix else {}),
                **scope_params,
            },
        )
        return int((row or {}).get("n") or 0)

    async def code_corpus_stats(
        self, org: str, ns: str, tokens: list[str]
    ) -> tuple[dict[str, int], int, float]:
        """(df per token, N chunks, mean token_count). The mean is BM25's avgdl.

        One read of `code_term_df`, the hourly snapshot of the numbers: the
        tokens' rows and the namespace's `term = ''` row (N and avgdl). A
        namespace the snapshot does not hold yet (no `''` row) is read from
        the corpus-stat MVs themselves, whose per-term states cost a granule
        of object storage per token on a cold cache."""
        if not tokens:
            return {}, 0, 0.0
        snap = await self._ch.query_all(
            """
            SELECT term, df, avgdl
            FROM loom.code_term_df
            WHERE org = {org:String} AND namespace = {ns:String}
              AND term IN {terms:Array(String)}
            """,
            {"org": org, "ns": ns, "terms": ["", *tokens]},
        )
        totals = next((r for r in snap if r["term"] == ""), None)
        if totals is not None:
            return (
                {str(r["term"]): int(r["df"]) for r in snap if r["term"] != ""},
                int(totals["df"]),
                float(totals["avgdl"] or 0.0),
            )
        # Two independent reads of two tables, gathered.
        df_rows, n_row = await asyncio.gather(
            self._ch.query_all(
                """
                SELECT term, toUInt64(uniqExactMerge(df_state)) AS df
                FROM loom.code_term_freq
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND term IN {tokens:Array(String)}
                GROUP BY term
                """,
                {"org": org, "ns": ns, "tokens": tokens},
            ),
            self._ch.query_one(
                """
                SELECT toUInt64(count()) AS n,
                       toFloat64(avgOrDefault(token_count)) AS avgdl
                FROM loom.code_doc_stats FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                """,
                {"org": org, "ns": ns},
            ),
        )
        return (
            {str(r["term"]): int(r["df"]) for r in df_rows},
            int(n_row["n"]) if n_row else 0,
            float(n_row.get("avgdl") or 0.0) if n_row else 0.0,
        )

    async def add_unit_signals(
        self, org: str, ns: str, deltas: list[tuple[str, float, float]]
    ) -> None:
        """(unit_id, positive, negative) increments; SummingMergeTree folds."""
        if not deltas:
            return
        now = _now()
        await self._ch.insert(
            "loom.code_unit_signal",
            [
                {
                    "org": org,
                    "namespace": ns,
                    "unit_id": uid,
                    "positive": pos,
                    "negative": neg,
                    "last_positive_at": now if pos > 0 else datetime(1970, 1, 1),
                }
                for uid, pos, neg in deltas
            ],
        )

    async def unit_signals(
        self, org: str, ns: str, unit_ids: list[str]
    ) -> dict[str, tuple[float, float, Any]]:
        """unit_id -> (positive, negative, last_positive_at) for candidates."""
        if not unit_ids:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT unit_id, sum(positive) AS pos, sum(negative) AS neg,
                   max(last_positive_at) AS last_pos
            FROM loom.code_unit_signal
            WHERE org = {org:String} AND namespace = {ns:String}
              AND unit_id IN {ids:Array(String)}
            GROUP BY unit_id
            """,
            {"org": org, "ns": ns, "ids": unit_ids[:200]},
        )
        return {str(r["unit_id"]): (float(r["pos"]), float(r["neg"]), r["last_pos"]) for r in rows}

    async def trace_by_run_id(self, org: str, ns: str, trace_run_id: str) -> dict[str, Any] | None:
        """The trace row an outcome refers to (bounded to recent partitions —
        outcomes arrive within a session, not weeks later)."""
        return await self._ch.query_one(
            """
            SELECT op, returned_ids, returned_paths, abstain, route, args_json
            FROM loom.code_search_trace
            WHERE org = {org:String} AND namespace = {ns:String}
              AND trace_run_id = {rid:String}
              AND ts > now() - INTERVAL 7 DAY
            ORDER BY ts DESC LIMIT 1
            """,
            {"org": org, "ns": ns, "rid": trace_run_id},
        )

    async def trace_outcomes(self, org: str, ns: str, *, days: int) -> list[dict[str, Any]]:
        """The last `days` of non-abstaining code.search traces joined with the outcomes
        clients reported for them, oldest first."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            """
            SELECT t.query AS query, t.route AS route, t.ts AS ts,
                   t.returned_ids AS ids, t.returned_paths AS paths,
                   t.returned_via AS via,
                   o.action AS action, o.targets AS targets
            FROM loom.code_search_trace AS t
            INNER JOIN loom.code_search_outcome AS o
                ON t.trace_run_id = o.trace_run_id
               AND t.org = o.org AND t.namespace = o.namespace
            WHERE t.org = {org:String} AND t.namespace = {ns:String}
              AND t.ts > now() - INTERVAL {days:UInt32} DAY
              AND t.op = 'code.search' AND t.abstain = 0
              AND length(t.returned_ids) > 0
            ORDER BY t.ts
            """,
            {"org": org, "ns": ns, "days": days},
        )
        return rows
