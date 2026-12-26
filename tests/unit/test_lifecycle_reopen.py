"""`lifecycle.reopen_by_id`: a person's withdrawn mark sets a rejected decision back to
active, clears its `rejection_reason`, stamps `updated_at` and moves its vectors with
it; a head no longer rejected is left. Every status write stamps `updated_at`, which
decision.review's reconcile compares with the record that asked for the status."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.memory.store import lifecycle
from server.memory.store.rows import identity_key
from tests.unit.test_status_mirror import _CH, _existing, _wire

AT = datetime(2026, 11, 3, 12, 0, 5)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "written_now", lambda: AT)


async def test_a_rejected_head_is_reopened_with_its_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(emb_status="rejected")
    # A reject's version keeps the head's review flag: no proposal, which only a
    # reviewer's permit serves.
    rejected = _existing("rejected").model_copy(update={"requires_review": False})
    _wire(monkeypatch, ch, rejected)
    (head,) = ch.heads.values()

    async def heads_by_ids(org: str, ns: str, ids: object, **kw: object) -> dict[str, object]:
        return {"m1": ch.heads[identity_key(head)]}

    async def current(keys: object, **kw: object) -> dict[object, object]:
        return {key: row for key, row in ch.heads.items() if key in keys}  # type: ignore[operator]

    async def head_versions(org: str, rows: list[dict[str, object]], **kw: object) -> object:
        return {lifecycle._key_in_org(r): int(r["version"]) for r in rows}  # type: ignore[call-overload]

    monkeypatch.setattr(lifecycle, "heads_by_ids_for_write", heads_by_ids)
    monkeypatch.setattr(lifecycle, "_head_versions", head_versions)
    monkeypatch.setattr("server.memory.store.write_fence.memory_rows_by_identity_keys", current)
    assert await lifecycle.reopen_by_id("o", "n", "m1", ch=ch) is True
    (memory,) = [rows for table, rows in ch.inserts if table == "loom.memory"]
    assert [(r["status"], r["rejection_reason"], r["updated_at"]) for r in memory] == [
        ("active", "", AT)
    ]
    vectors = [r for table, rows in ch.inserts if table == "loom.memory_embeddings" for r in rows]
    assert vectors and {r["status"] for r in vectors} == {"active"}


async def test_a_head_that_is_not_rejected_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _wire(monkeypatch, ch, _existing("active"))
    assert await lifecycle.reopen_by_id("o", "n", "m1", ch=ch) is False
    assert ch.inserts == []


async def test_both_status_writes_under_postgres_stamp_updated_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict[str, object]] = []

    def build(head: object, **over: object) -> dict[str, object]:
        built.append(over)
        return dict(over)

    async def insert(rows: object, heads: object, **kw: object) -> None:
        then = kw.get("then")
        if then is not None:
            await then()  # type: ignore[operator]

    async def vectors(rows: object, *, status: str, ch: object) -> None:
        return None

    monkeypatch.setattr(lifecycle, "build_memory_version_row", build)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(lifecycle, "version_over", lambda head: 7)
    monkeypatch.setattr(lifecycle, "_status_vectors", vectors)
    head = _existing("rejected")
    assert await lifecycle._write_status([head], status="active", reason="", ch=None)
    assert await lifecycle._write_status([head], status="rejected", reason="r", ch=None)
    assert [(b["status"], b["rejection_reason"], b["updated_at"]) for b in built] == [
        ("active", "", AT),
        ("rejected", "r", AT),
    ]
