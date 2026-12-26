"""Candidate reads over a checked repository inventory. Other reads keep their SQL."""

from __future__ import annotations

from typing import Any

from server.code.domain.search_scope import SearchScope
from server.code.store.index.preview_parts import Inventory
from server.code.store.index.preview_rows import Candidates, Row
from server.code.store.index.repo import CodeRepo

Key = tuple[str, str, str]


class PreviewRepo(CodeRepo):
    """Use prepared rows only for the exact namespace and model they came from."""

    def __init__(self, base: CodeRepo, key: Key, parts: Inventory, data: Candidates) -> None:
        super().__init__(base._ch)
        self._key = key
        self._populated = parts.populated
        self._data = data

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
    ) -> list[Row]:
        if (org, ns, model) == self._key and not path_prefix and scope is None:
            return self._data.lexical(tokens, idfs, pool, locations_only)
        return await super().lexical_search_chunks(
            org,
            ns,
            model,
            tokens,
            idfs,
            path_prefix=path_prefix,
            pool=pool,
            scope=scope,
            locations_only=locations_only,
        )

    async def code_corpus_stats(
        self, org: str, ns: str, tokens: list[str]
    ) -> tuple[dict[str, int], int, float]:
        if (org, ns) != self._key[:2] or not tokens:
            return await super().code_corpus_stats(org, ns, tokens)
        corpus = self._data.corpus
        return {t: corpus.df[t] for t in tokens if t in corpus.df}, corpus.total, corpus.average

    async def symbols_fuzzy(
        self,
        org: str,
        ns: str,
        needle: str,
        *,
        limit: int = 25,
        path: str = "",
        tests_only: bool = False,
        vote_only: bool = False,
    ) -> list[Row]:
        names = self._data.names
        if (
            (org, ns) == self._key[:2]
            and vote_only
            and names is not None
            and needle
            and needle.isascii()
            and not path
            and not tests_only
        ):
            word = needle.lower().encode()
            return [{"hit": 1}] if any(word in name for name in names) else []
        return await super().symbols_fuzzy(
            org, ns, needle, limit=limit, path=path, tests_only=tests_only, vote_only=vote_only
        )

    def _unpopulated(self, org: str, ns: str, table: str) -> bool:
        return (org, ns) == self._key[:2] and table not in self._populated

    async def symbol_stats(self, org: str, ns: str, symbol_ids: list[str]) -> dict[str, Row]:
        if self._unpopulated(org, ns, "code_symbol_stats"):
            return {}
        return await super().symbol_stats(org, ns, symbol_ids)

    async def unit_signals(
        self, org: str, ns: str, unit_ids: list[str]
    ) -> dict[str, tuple[float, float, Any]]:
        if self._unpopulated(org, ns, "code_unit_signal"):
            return {}
        return await super().unit_signals(org, ns, unit_ids)

    async def pr_corpus_stats(
        self,
        org: str,
        ns: str,
        tokens: list[str],
        *,
        before: Any = None,
        within_head: bool = True,
    ) -> tuple[list[int], int]:
        if self._unpopulated(org, ns, "code_pr_history"):
            return [0] * len(tokens), 0
        return await super().pr_corpus_stats(
            org, ns, tokens, before=before, within_head=within_head
        )
