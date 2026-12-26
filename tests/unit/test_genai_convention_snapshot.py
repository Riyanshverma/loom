"""The GenAI convention release Loom's model spans follow, and the keys each span carries,
pinned in snapshots/genai_attributes.json. A convention upgrade is one change: the
version and key constants in server/observability/genai.py, and this snapshot rewritten
with LOOM_UPDATE_GENAI_SNAPSHOT=1."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.observability import genai

SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "genai_attributes.json"
_STAGE = "hyde"
_MODEL = "claude-haiku-4-5"
_EMBEDDER = "text-embedding-3-small"
# Span names as the conventions write them, from the names this run gives.
_NAMES = {
    f"chat {_MODEL}": "<operation> <model>",
    f"llm.{_STAGE}": "llm.<stage>",
}


class _Keys(dict[str, Any]):
    def set_attribute(self, key: str, value: Any) -> None:
        self[key] = value


async def _refused() -> None:
    raise ConnectionError("refused")


async def _answered() -> str:
    return "answer"


async def _spans(monkeypatch: pytest.MonkeyPatch) -> tuple[list[ReadableSpan], set[str]]:
    """One model call whose first request fails and whose second is billed with every
    usage share, and one embedder call; with the identity keys the spans were stamped with."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    genai.set_identity(
        org="acme", namespace="notes", user_id="u-1", session_id="s-1", capture_level="all"
    )
    with genai.llm_stage(_STAGE):
        with genai.provider_call(provider="anthropic", model=_MODEL) as call:
            with contextlib.suppress(ConnectionError):
                await call.send(_refused())
            await call.send(_answered())
            call.record_accounting(usage_status="reported", price_model=_MODEL, reasoning_tokens=7)
            call.record_usage(
                1000,
                50,
                priced=True,
                cached_input_tokens=600,
                cache_write_5m_tokens=100,
                cache_write_1h_tokens=50,
                reasoning_tokens=7,
                price_model=_MODEL,
            )
            call.record_content(system="system prompt", user="question", output="answer")
        with genai.embedding_span(provider="openai", model=_EMBEDDER) as embed:
            embed.set_tier("miss")
            embed.record_usage(billed_tokens=30, cached_tokens=10, cache_hits=1, cache_misses=1)
    identity = _Keys()
    genai.stamp_identity(identity)
    provider.shutdown()
    return list(exporter.get_finished_spans()), set(identity)


def _shape(span: ReadableSpan, identity: set[str]) -> dict[str, Any]:
    return {
        "name": _NAMES.get(span.name, span.name),
        "kind": span.kind.name,
        "keys": sorted(set(span.attributes or {}) - identity),
    }


def test_model_spans_follow_the_pinned_convention(monkeypatch: pytest.MonkeyPatch) -> None:
    spans, identity = asyncio.run(_spans(monkeypatch))
    failed, billed, call, embed = spans
    record = {
        "convention": genai.GENAI_CONVENTION_VERSION,
        "spans": {
            "inference": _shape(billed, identity),
            "inference_failed": _shape(failed, identity),
            "provider_call": _shape(call, identity),
            "embeddings": _shape(embed, identity),
        },
    }
    if os.environ.get("LOOM_UPDATE_GENAI_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert snapshot["convention"] == genai.GENAI_CONVENTION_VERSION
    assert snapshot == record, (
        "a model span's keys changed: when the change is intended, run "
        "LOOM_UPDATE_GENAI_SNAPSHOT=1 .venv/bin/python -m pytest "
        "tests/unit/test_genai_convention_snapshot.py and review the diff"
    )
    allowed = genai.CONVENTION_KEYS | {genai.K_COST}
    for span in spans:
        emitted = {k for k in span.attributes or {} if k.startswith("gen_ai.")} - identity
        assert emitted <= allowed, (span.name, sorted(emitted - allowed))
    assert not [k for k in set(call.attributes or {}) - identity if k.startswith("gen_ai.")]
