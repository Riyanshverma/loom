"""knowledge.grep's memory per call: the hit text is fetched a sub-batch of at most
GREP_TEXT_FETCH_MAX bytes at a time and each document is scanned as its one UTF-8
encoding, so a call holds about GREP_PEAK_FACTOR times a sub-batch at its peak, whatever
the batch's text. Measured with tracemalloc on a 40 MiB batch of hit rows that includes a
maximum-size CJK document, whose `str` takes 2 bytes a character and its UTF-8 3. The fake
driver answers each text as one new `str` built at its size: the decoder's own transient
(CPython widens a UTF-8 decode through a 1-byte and then a 2-byte buffer) is the driver's,
spent before the call holds any text of the sub-batch."""

from __future__ import annotations

import tracemalloc
from typing import Any

import pytest

from server.core import pg
from server.knowledge.api.models_grep import KnowledgeGrepInput
from server.knowledge.app import copy_freshness, grep
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.store import document_grep
from server.knowledge.store.document_grep import GrepKey, GrepRow
from tests.unit.clock_fake import ManualClock

MIB = 1024 * 1024


def _documents() -> dict[tuple[str, str], list[str]]:
    """32 documents of 1 MiB of ASCII lines and one of 8 MiB of CJK lines, as lines."""
    ascii_line = "the quick brown fox jumps over the lazy dog, 0123456789 " * 2 + "\n"
    docs = {("team", f"a{i:02}.md"): [ascii_line] * -(-MIB // len(ascii_line)) for i in range(32)}
    cjk_line = "文档的每一行都要逐行检查" * 3 + "\n"
    count = -(-grep.GREP_TEXT_FETCH_MAX // len(cjk_line.encode()))
    docs[("team", "cjk.md")] = [cjk_line] * count
    return docs


async def test_hit_text_held_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _documents()
    sizes = {k: sum(len(line.encode()) for line in lines) for k, lines in docs.items()}
    assert sum(sizes.values()) >= 40 * MIB
    fetched: list[tuple[int, int]] = []  # (keys, bytes) of each Q-G3

    async def keys(org: str, namespaces: Any, *, after: Any, limit: int, **_: Any) -> list[Any]:
        return [GrepKey(*k) for k in sorted(docs) if after is None or k > after[:2]][:limit]

    async def rows(org: str, namespaces: Any, *, after: Any, through: Any, **_: Any) -> Any:
        return [
            GrepRow(*k, 1, size, True)
            for k, size in sorted(sizes.items())
            if (after is None or k > after[:2]) and k <= tuple(through)
        ]

    async def texts(org: str, asked: Any, **_: Any) -> dict[GrepKey, tuple[int, str]]:
        fetched.append((len(asked), sum(sizes[tuple(k)] for k in asked)))
        return {GrepKey(*k): (1, "".join(docs[tuple(k)])) for k in asked}

    async def withheld(org: str, namespaces: Any, **_: Any) -> Withheld:
        return Withheld()

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace]

    # A slow scan under tracemalloc can spend the page deadline before the final key read.
    monkeypatch.setattr(grep, "time", ManualClock())
    monkeypatch.setattr(document_grep, "grep_keys", keys)
    monkeypatch.setattr(document_grep, "grep_rows", rows)
    monkeypatch.setattr(document_grep, "grep_texts", texts)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(grep, "readable_namespaces", readable)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    # No needle is in the text: every document is lowered a window at a time and passed.
    request = KnowledgeGrepInput(org="o", namespace="team", pattern="NEEDLE", ignore_case=True)

    tracemalloc.start()
    try:
        out = await grep.handle_knowledge_grep(request)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (out.lines, out.scanned_documents, out.truncated) == ([], len(docs), False)
    assert all(n == 1 or size <= grep.GREP_TEXT_FETCH_MAX for n, size in fetched), fetched
    assert sum(size for _, size in fetched) == sum(sizes.values())
    assert peak < grep.GREP_PEAK_FACTOR * grep.GREP_TEXT_FETCH_MAX, peak / MIB
