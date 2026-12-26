"""A probe of the embedding provider goes to the provider, never to a cache: a vector an
earlier call cached for the request's org would answer for a provider that is down."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.embedding.outage import PROBE_TEXT, Outage, send_probe
from server.knowledge.app import conversations
from server.observability.genai import cache_org, cleared_identity, set_identity


class _Scoped:
    """An embedder that records each call's texts and the org its cache would be read for."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append((list(texts), cache_org()))
        return [[0.1, 0.2] for _ in texts]


async def _outage_probe(e: Any) -> Any:
    return await Outage().probe(e)


@pytest.mark.parametrize(
    "probe",
    [send_probe, _outage_probe, conversations._probe],
    ids=["send_probe", "Outage.probe", "conversations._probe"],
)
async def test_a_probe_made_for_a_request_reads_no_cache(
    probe: Callable[[Any], Awaitable[Any]],
) -> None:
    """Fails when a probe made under an admitted request's identity is scoped by the
    request's org: the embedder's cache (`split_cached`, `cached_embed`) would then answer
    it. A worker's identity reads no cache (`admitted_org`)."""
    e = _Scoped()
    with cleared_identity():
        set_identity(org="acme", operation="knowledge.ingest")
        assert cache_org() == "acme"  # the request's own embeds read the org's cache
        await probe(e)
    assert e.calls == [([PROBE_TEXT], "")]
