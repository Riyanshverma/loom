"""The statements of `server.memory.store.decision_reviews`: no statement aliases
anything `AS memory_id` (ClickHouse would read a String where the UUID sort column
belongs), keyset parameters are typed, a decision past the record limit is named rather
than cut, an answer past the row limit goes on from the pair it was cut at, the pairs
are bound a form field at a time, and the leg's state is one committed row."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch_params
from server.memory.store import decision_reviews as store
from tests.unit.ch_fake import RecordingCH

AT = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def _ids(n: int) -> list[str]:
    return sorted(str(uuid.UUID(int=i + 1)) for i in range(n))


def _row(ns: str, mid: str, n: int) -> dict[str, Any]:
    return {
        "namespace": ns,
        "mid": mid,
        "at": AT,
        "review_id": f"{mid}-{n:04d}",
        "action": "confirm",
        "via": "decision.review",
        "actor": "human:a@x",
        "participant": 0,
        "sha256_before": "s",
        "sha256_after": "s",
        "fields": [],
        "reason": "",
        "note": "",
        "withdraws": "",
    }


def _no_memory_id_alias(sql: str) -> None:
    assert not re.search(r"AS\s+memory_id\b", sql, re.I), sql


async def test_records_of_names_a_decision_past_the_limit_and_reads_its_neighbours() -> None:
    a, b, c = _ids(3)
    cap = store.MAX_RECORDS_PER_DECISION
    rows = [_row("ns", a, 0), *(_row("ns", b, i) for i in range(cap + 1)), _row("ns", c, 0)]
    ch = RecordingCH().on("FROM loom.decision_reviews", rows)
    read = await store.records_of(
        "o", [("ns", a), ("ns", b), ("ns", c), ("ns", "not-a-uuid")], ch=ch
    )
    assert read.over_cap == frozenset({b}) and read.unread(b)
    with pytest.raises(store.RecordsTooMany):
        read.get(b)
    assert [len(read.get(a)), len(read.get(c))] == [1, 1]
    (call,) = ch.calls
    _no_memory_id_alias(call.sql)
    assert "toString(memory_id) AS mid" in call.sql
    assert "(namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}" in call.sql
    assert "ORDER BY namespace, mid, at, review_id" in call.sql
    assert "LIMIT {per_decision_plus_one:UInt32} BY namespace, mid" in call.sql
    assert call.params["pairs"] == [("ns", a), ("ns", b), ("ns", c)]
    assert call.params["per_decision_plus_one"] == cap + 1


async def test_an_answer_past_the_row_limit_goes_on_from_the_pair_it_was_cut_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "MAX_RECORDS_READ", 5)
    ids = _ids(5)
    every = [_row("ns", m, i) for m in ids for i in range(2)]

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked = set(params["pairs"])
        return [r for r in every if (r["namespace"], r["mid"]) in asked][: params["read_plus_one"]]

    ch = RecordingCH().on("FROM loom.decision_reviews", answer)
    read = await store.records_of("o", [("ns", m) for m in ids], ch=ch)
    assert [len(read.get(m)) for m in ids] == [2, 2, 2, 2, 2]
    # Each answer is cut inside its third decision, read again by the next statement.
    assert [c.params["pairs"] for c in ch.calls] == [
        [("ns", m) for m in ids],
        [("ns", m) for m in ids[2:]],
        [("ns", m) for m in ids[4:]],
    ]
    assert ch.calls[0].params["read_plus_one"] == 6


async def test_records_of_binds_the_pairs_a_form_field_at_a_time() -> None:
    # 2,500 decisions of one namespace render past one form field as a single list.
    wanted = [("policies", m) for m in _ids(2_500)]
    assert not ch_params.fits(wanted)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_row(ns, mid, 0) for ns, mid in params["pairs"]]

    ch = RecordingCH().on("FROM loom.decision_reviews", answer)
    read = await store.records_of("o", wanted, ch=ch)
    assert len(ch.calls) > 1
    assert all(ch_params.fits(c.params["pairs"]) for c in ch.calls)
    assert [p for c in ch.calls for p in c.params["pairs"]] == wanted
    assert all(len(read.get(mid)) == 1 for _, mid in wanted)


async def test_the_backfill_candidates_compare_the_raw_column() -> None:
    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    await store.attested_without_records("o", "ns", limit=10, ch=ch)
    (call,) = ch.calls
    _no_memory_id_alias(call.sql)
    assert "toString(memory_id) AS mid" in call.sql
    assert "memory_id NOT IN (SELECT memory_id FROM loom.decision_reviews" in " ".join(
        call.sql.split()
    )


async def test_the_reconcile_page_binds_a_typed_keyset() -> None:
    ch = RecordingCH().on("FROM loom.decision_reviews", [{"namespace": "ns", "mid": "m"}])
    since = datetime(2026, 1, 1)
    assert await store.reviewed_since("o", since, after=None, limit=50, ch=ch) == [("ns", "m")]
    await store.reviewed_since("o", since, after=("ns", _ids(1)[0]), limit=50, ch=ch)
    first, later = ch.calls
    _no_memory_id_alias(first.sql)
    assert "SELECT DISTINCT namespace, memory_id, toString(memory_id) AS mid" in first.sql
    assert "(namespace, memory_id) > ({after_ns:String}, {after_id:UUID})" in first.sql
    assert "toUUID(" not in first.sql and "ORDER BY namespace, memory_id" in first.sql
    assert (first.params["has_after"], first.params["after_ns"], first.params["after_id"]) == (
        0,
        "",
        store.ZERO_UUID,
    )
    assert (later.params["has_after"], later.params["after_id"]) == (1, _ids(1)[0])


async def test_the_leg_state_is_one_committed_row_read_final() -> None:
    ch = RecordingCH()
    await store.save_leg_state("o", {"after": ["ns", "m"], "pending": []}, ch=ch)
    (row,) = ch.inserted("loom.code_index_state")
    assert (row["org"], row["namespace"], row["state_key"], row["state_value"]) == (
        "o",
        "",
        "decision_review_leg",
        "",
    )
    saved = row["detail"]
    ch = RecordingCH().on("loom.code_index_state FINAL", [{"detail": saved}])
    assert await store.leg_state("o", ch=ch) == {"after": ["ns", "m"], "pending": []}
    (read,) = ch.calls
    assert "namespace = ''" in read.sql and read.params["key"] == "decision_review_leg"
    assert await store.leg_state("o", ch=RecordingCH(strict=False)) == {}
    bad = RecordingCH().on("code_index_state", [{"detail": json.dumps([1, 2])}])
    assert await store.leg_state("o", ch=bad) == {}


async def test_deletes_wait_for_every_replica() -> None:
    ch = RecordingCH()
    await store.delete_by_memory_ids("o", "ns", _ids(2), ch=ch)
    await store.delete_by_review_ids("o", "ns", _ids(1)[0], ["r1"], ch=ch)
    assert all("lightweight_deletes_sync = 2" in c.sql for c in ch.calls) and len(ch.calls) == 2


async def test_versions_by_hashes_keys_each_version_by_its_hash_as_text() -> None:
    """ClickHouse answers a FixedString hash as bytes: the version is keyed by the hex
    text the review record holds, never by the bytes' repr."""
    from server.memory.store import history
    from server.memory.store.rows import Identity

    sha = "a" * 64
    version = {
        "memory_id": "m",
        "version": 3,
        "value": "Ship on Friday.",
        "value_json": "",
        "source_class": "",
    }
    ch = RecordingCH().on(
        "FROM loom.memory_versions FINAL", [{**version, "content_sha256": sha.encode()}]
    )
    identity = Identity(org="o", namespace="ns", agent="a", user_id="-", session_id="-")
    found = await history.versions_by_hashes(identity, "k", [sha, ""], ch=ch)
    assert list(found) == [sha] and found[sha].value == "Ship on Friday."
    (call,) = ch.calls
    assert "LIMIT 1 BY content_sha256" in call.sql and call.params["hashes"] == [sha]
