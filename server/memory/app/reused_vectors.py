"""An embedder that remembers each text's vector, for a write that starts over
(`memory.set`, `memory.bulk_set`): no text is embedded twice."""

from __future__ import annotations

from collections.abc import Callable
from functools import cached_property

from server.embedding.documents import document_vectors
from server.embedding.embedder import Embedder


class ReusedVectors:
    """`build` runs at the first use: a write that embeds nothing needs no embedder, and one
    that cannot be built must not answer before the write's own refusals."""

    def __init__(self, build: Callable[[], Embedder]) -> None:
        self._build = build
        self._queries: dict[str, list[float]] = {}
        self._documents: dict[str, list[float]] = {}

    @cached_property
    def _embedder(self) -> Embedder:
        return self._build()

    @property
    def model_name(self) -> str:
        return self._embedder.model_name

    @property
    def dim(self) -> int:
        return self._embedder.dim

    @property
    def max_input_tokens(self) -> int | None:
        return self._embedder.max_input_tokens

    def count_tokens(self, text: str) -> int:
        return self._embedder.count_tokens(text)

    async def embed(self, text: str) -> list[float]:
        if text not in self._queries:
            self._queries[text] = await self._embedder.embed(text)
        return self._queries[text]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        missing = list(dict.fromkeys(t for t in texts if t not in self._documents))
        if missing:
            vectors = await document_vectors(self._embedder, missing, path="memory")
            self._documents.update(zip(missing, vectors, strict=True))
        return [self._documents[t] for t in texts]
