"""knowledge.search's ranked lexical leg ranks first and reads rows second: what the
ranking statement names, which statements each case of the page rule sends, and that
the page equals the one a single statement ordered by `(score DESC, distance ASC, key)`
returns. The chunks here are hand-built `(key, score, distance)` rows behind a client
that answers the leg's three statements, and the read of the rows' distances from their
copy beside the rows', as ClickHouse does."""

from __future__ import annotations

import asyncio
import random
import re
import struct
from typing import Any

import pytest

from server.knowledge.app import lexical_leg
from server.knowledge.app.search import ChunkHit, HybridSearchQuery, lexical_search
from server.knowledge.domain import ranked_page
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import lexical

Key = tuple[str, str, int, int]
Row = tuple[Key, float, float]  # key, score, distance


def _bits(score: float) -> int:
    return int(struct.unpack("<Q", struct.pack("<d", score))[0])


def _key(i: int) -> Key:
    return ("ns", f"kb://doc-{i:04d}", 0, 1)


class Chunks:
    """`loom.chunks` as the leg's statements see it: the ranking by `(score DESC, key)`
    cut at its window, the group statement by distance alone (a full tie in the reverse
    of key order, since ClickHouse promises none) and the row read at exact keys. A
    key may hold several rows: a statement returns one of them where it says
    `LIMIT 1 BY` the key, and every row otherwise, up to its limit."""

    ONE_A_KEY = "LIMIT 1 BY namespace, source_uri, chunk_idx, doc_version LIMIT"

    def __init__(self, rows: list[Row], *, retired: set[Key] | None = None) -> None:
        self.rows = rows
        self.retired = retired or set()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.settings: list[dict[str, Any]] = []
        # The parameters of each read of the copy's distances.
        self.measured: list[dict[str, Any]] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        sql = " ".join(sql.split())
        if "FROM loom.chunk_ivf" in sql and "keys" in params:
            # The copy's distances at the keys, read beside the rows (`vector_copy.distances`):
            # each key's first row's.
            self.measured.append(params)
            wanted = {tuple(key) for key in params["keys"]}
            first: dict[Key, float] = {}
            for key, _score, d in self.rows:
                if key in wanted:
                    first.setdefault(key, d)
            return [{**self._named(key), "distance": d} for key, d in first.items()]
        self.settings.append(dict(settings or {}))
        if "{keys:Array(Tuple(" in sql:
            self.calls.append(("rows", sql, params))
            wanted = {tuple(key) for key in params["keys"]}
            held = [r for r in self.rows if r[0] in wanted and r[0] not in self.retired]
            return [
                {**self._named(key), "content": key[1], "context": "", "tags": [], "distance": d}
                for key, _score, d in self._returned(held, sql)[: params["limit"]]
            ]
        if "{bits:UInt64}" in sql:
            self.calls.append(("group", sql, params))
            tied = [r for r in self.rows if _bits(r[1]) == params["bits"]]
            tied.sort(key=lambda r: r[0], reverse=True)
            tied.sort(key=lambda r: r[2])
            return [{**self._named(key), "distance": d} for key, _s, d in tied[: params["places"]]]
        self.calls.append(("ranking", sql, params))
        ranked = self._returned(sorted(self.rows, key=lambda r: (-r[1], r[0])), sql)
        return [
            {**self._named(key), "lexical": score, "lexical_bits": _bits(score)}
            for key, score, _d in ranked[: params["window"]]
        ]

    def _returned(self, rows: list[Row], sql: str) -> list[Row]:
        """`rows` in their order, the first of each key alone where `sql` says so."""
        if self.ONE_A_KEY not in sql:
            return rows
        kept: dict[Key, Row] = {}
        for row in rows:
            kept.setdefault(row[0], row)
        return list(kept.values())

    @staticmethod
    def _named(key: Key) -> dict[str, Any]:
        return dict(zip(("namespace", "source_uri", "chunk_idx", "doc_version"), key, strict=True))

    def sent(self) -> list[str]:
        return [kind for kind, _sql, _params in self.calls]


def _q(top_k: int = 5, **overrides: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("ns",),
        "embedding_model": "m",
        "query_vec": [0.1] * 4,
        "top_k": top_k,
        "tokens": ["deploy"],
        "idfs": [1.5],
        "avgdl": 120.0,
    }
    base.update(overrides)
    return HybridSearchQuery(**base)


def _reference(rows: list[Row], top_k: int) -> list[tuple[Key, float, float]]:
    """The page one statement ordered by `(score DESC, distance ASC, key)` returns."""
    return sorted(rows, key=lambda r: (-r[1], r[2], r[0]))[:top_k]


def _page(hits: list[ChunkHit]) -> list[tuple[Key, float, float]]:
    return [
        ((h.namespace, h.source_uri, h.chunk_idx, h.doc_version), h.lexical_score, h.distance)
        for h in hits
    ]


async def test_the_ranking_statement_names_neither_embedding_nor_content() -> None:
    """Fails when the ranking reads the vector or the stored text of every candidate:
    it selects the key, the score and the score's bits, and orders by score, then key."""
    ch = Chunks([(_key(i), 1.0, 0.5) for i in range(3)])
    await lexical_search(_q(), ch=ch)
    kind, sql, params = ch.calls[0]
    assert kind == "ranking"
    assert not re.search(r"\b(embedding|content|context|cosineDistance)\b", sql)
    assert sql.startswith(
        f"WITH {lexical.WORDS} AS words "
        "SELECT namespace, source_uri, chunk_idx, doc_version, arraySum("
    )
    assert "AS lexical, reinterpretAsUInt64(lexical) AS lexical_bits FROM loom.chunks" in sql
    assert "arrayMap(tok -> countEqual(words, tok), {toks:Array(String)})" in sql
    assert "* length(words) / {avgdl:Float32}" in sql
    # A candidate holds a query token among the words the score counts, and has text.
    assert "AND hasAny(words, {toks:Array(String)}) AND content_lc != ''" in sql
    # One row a key, after the order and before the window's cut.
    assert sql.endswith(
        "ORDER BY lexical DESC, namespace, source_uri, chunk_idx, doc_version "
        "LIMIT 1 BY namespace, source_uri, chunk_idx, doc_version LIMIT {window:UInt32}"
    )
    # Twice the page, so a tie group that ends inside it is ordered by exact distance.
    assert params["window"] == 10 and params["toks"] == ["deploy"]
    assert params["idfs"] == [1.5] and params["avgdl"] == 120.0


async def test_the_ranking_and_the_group_carry_the_token_guard_with_direct_read_off() -> None:
    """Fails when the ranking or the group statement lacks the guard the text indexes
    skip by, lets the guard decide in place of the score's candidate test, or reads
    from the text index directly, which can drop rows under `ORDER BY ... LIMIT`."""
    ch = Chunks([(_key(i), 1.0, 0.5) for i in range(12)])
    await lexical_search(_q(top_k=3), ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"]
    for (_kind, sql, params), settings in zip(ch.calls[:2], ch.settings[:2], strict=True):
        assert lexical.TOKEN_GUARD in sql and lexical.CANDIDATE in sql
        assert params["itoks"] == ["deploy"]
        assert settings == {"query_plan_direct_read_from_text_index": 0}
        for name in ("hasAllTokens", "hasToken", "searchAny", "searchAll", "PREWHERE"):
            assert name not in sql


def test_the_plan_names_the_tie_group_and_its_places() -> None:
    """The page rule over score bits alone: fails when a group the cut does not split
    costs a read, or a split one is not named with the places it fills."""
    plan = ranked_page.plan
    # No rows; fewer rows than the page; exactly the page.
    assert plan([], top_k=3, window=6) == ranked_page.Plan("none", 0)
    assert plan([9, 8], top_k=3, window=6) == ranked_page.Plan("none", 2)
    assert plan([9, 8, 8], top_k=3, window=6) == ranked_page.Plan("none", 3)
    # The row after the cut has another score: the group (8, 8) is whole on the page.
    assert plan([9, 8, 8, 7, 7, 7], top_k=3, window=6) == ranked_page.Plan("none", 3)
    # The cut splits (8, 8, 8), which ends before the window does.
    assert plan([9, 8, 8, 8, 7, 7], top_k=3, window=6) == ranked_page.Plan(
        "rows", 1, start=1, end=4, places=2, bits=8
    )
    # The group runs to the last row, and the ranking returned all there is.
    assert plan([9, 8, 8, 8, 8], top_k=3, window=6) == ranked_page.Plan(
        "rows", 1, start=1, end=5, places=2, bits=8
    )
    # The group runs to the end of a full window: rows of it may follow.
    assert plan([9, 8, 8, 8, 8, 8], top_k=3, window=6) == ranked_page.Plan(
        "shortlist", 1, start=1, end=6, places=2, bits=8
    )
    assert plan([8] * 6, top_k=3, window=6) == ranked_page.Plan(
        "shortlist", 0, start=0, end=6, places=3, bits=8
    )
    assert plan([9, 8], top_k=0, window=0) == ranked_page.Plan("none", 0)


async def test_a_group_not_split_by_the_cut_reads_only_the_page() -> None:
    """Fails when a page whose cut falls between two scores reads a row beyond it or
    sends the group statement: one ranking and one row read of `top_k` keys."""
    rows = [(_key(i), 9.0 - i // 2, 0.9 - i / 100) for i in range(12)]  # pairs of one score
    ch = Chunks(rows)
    hits = await lexical_search(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "rows"]
    assert sorted(tuple(k) for k in ch.calls[1][2]["keys"]) == [_key(i) for i in range(4)]
    # Inside the page a pair of one score is ordered by distance, not by key.
    assert _page(hits) == _reference(rows, 4)
    assert [h.source_uri for h in hits] == [_key(i)[1] for i in (1, 0, 3, 2)]
    assert all(h.score == h.lexical_score for h in hits)


async def test_fewer_candidates_than_the_page_is_one_ranking_and_one_row_read() -> None:
    rows = [(_key(i), 2.0, 0.1 * i) for i in range(3)]
    ch = Chunks(rows)
    hits = await lexical_search(_q(top_k=5), ch=ch)
    assert ch.sent() == ["ranking", "rows"] and _page(hits) == _reference(rows, 5)
    # No candidate: the ranking alone.
    ch = Chunks([])
    assert await lexical_search(_q(), ch=ch) == [] and ch.sent() == ["ranking"]


async def test_a_group_that_ends_inside_the_window_is_ordered_by_exact_distance() -> None:
    """Fails when a tie group the cut splits fills its places in key order: the group's
    rows are read with their distances, and the nearest take the places."""
    top = [(_key(0), 9.0, 0.9), (_key(1), 8.0, 0.8)]
    tied = [(_key(i), 5.0, 1.0 - i / 10) for i in range(2, 7)]  # the last key is nearest
    rest = [(_key(i), 1.0, 0.0) for i in range(7, 30)]
    rows = [*top, *tied, *rest]
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "rows"] and not page.shortlisted
    # The two rows above the group and the whole group, and nothing below it.
    assert sorted(tuple(k) for k in ch.calls[1][2]["keys"]) == [_key(i) for i in range(7)]
    assert _page(page.hits) == _reference(rows, 4)
    assert [h.source_uri for h in page.hits] == [_key(i)[1] for i in (0, 1, 6, 5)]


async def test_a_group_that_overflows_the_window_issues_one_group_statement() -> None:
    """Fails when a tie group larger than the ranked rows is cut in key order, or its
    vectors are read for every row: one statement orders the group by a bare distance
    for the places it fills, and only those rows are read."""
    top = [(_key(0), 9.0, 0.9)]
    tied = [(_key(i), 5.0, 1.0 - i / 1000) for i in range(1, 400)]  # the last keys are nearest
    rows = [*top, *tied]
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"] and page.shortlisted
    _kind, sql, params = ch.calls[1]
    assert params["bits"] == _bits(5.0) and params["places"] == 3 + CANDIDATE_SPARE_KEYS
    # The group's copy rows are ranked, among the keys of the chunks the group selects.
    assert sql.startswith(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance FROM loom.chunk_ivf WHERE"
    )
    assert (
        f"IN (WITH {lexical.WORDS} AS words "
        "SELECT namespace, source_uri, chunk_idx, doc_version FROM loom.chunks WHERE"
    ) in sql
    assert "AND hasAny(words, {toks:Array(String)}) AND content_lc != ''" in sql
    assert "AND reinterpretAsUInt64(arraySum(" in sql and ") = {bits:UInt64}" in sql
    # One ascending sort key that is the bare distance: the shape the compact-code read
    # serves. A second key would read every candidate's vector.
    assert "ORDER BY distance ASC LIMIT {places:UInt32}" in sql
    assert not re.search(r"\bcontent\b", sql)
    assert len(ch.calls[2][2]["keys"]) == 4
    assert _page(page.hits) == _reference(rows, 4)
    assert [h.source_uri for h in page.hits] == [_key(i)[1] for i in (0, 399, 398, 397)]


async def test_a_full_tie_returns_in_key_order() -> None:
    """Fails when rows of one score and one distance return in the order a statement
    happened to produce them: read as rows, they fill their places in key order."""
    rows = [(_key(i), 5.0, 0.25) for i in range(7)]
    random.Random(7).shuffle(rows)
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "rows"]
    assert [h.source_uri for h in page.hits] == [_key(i)[1] for i in range(4)]
    # A group ordered through the group statement returns its rows in key order too,
    # whichever of the fully tied rows that statement picked.
    many = [(_key(i), 5.0, 0.25) for i in range(40)]
    page = await lexical_leg.rank(_q(top_k=4), ch=Chunks(many))
    assert page.shortlisted and len(page.hits) == 4
    uris = [h.source_uri for h in page.hits]
    assert uris == sorted(uris)


@pytest.mark.parametrize("seed", range(40))
async def test_every_page_equals_the_single_statement_s(seed: int) -> None:
    """Fails when some mix of scores, group sizes and page sizes returns another page
    than one statement ordered by `(score DESC, distance ASC, key)`. Distances are
    distinct, so that order is total and a group of any size has one right answer."""
    rng = random.Random(seed)
    n, top_k = rng.randrange(0, 90), rng.randrange(1, 12)
    scores = [float(rng.randrange(1, rng.choice((2, 4, 30)))) for _ in range(n)]
    distances = rng.sample(range(10_000), n)
    rows = [(_key(i), scores[i], distances[i] / 10_000) for i in range(n)]
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=top_k), ch=ch)
    assert _page(page.hits) == _reference(rows, top_k)
    assert ch.sent()[0] == "ranking" and ch.sent().count("group") <= 1
    assert page.shortlisted is ("group" in ch.sent())


async def test_a_key_the_row_read_does_not_return_is_dropped() -> None:
    """Fails when a chunk retired between the ranking and the row read is served from
    the ranking alone, or another row stands in for it: the row read decides."""
    rows = [(_key(i), 9.0 - i, 0.5) for i in range(6)]
    ch = Chunks(rows, retired={_key(1)})
    hits = await lexical_search(_q(top_k=3), ch=ch)
    assert [h.source_uri for h in hits] == [_key(0)[1], _key(2)[1]]


async def test_a_key_that_holds_several_rows_is_one_hit() -> None:
    """Ten keys of distinct scores, the first of three rows and the others of two.
    Fails when a key's second row takes a place of the ranked window, or a place of
    the row read's limit: the page would hold fewer keys than it was asked for, or
    leave out a chunk that ranks inside it."""
    rows = [(_key(i), 9.0 - i, 0.5) for i in range(10) for _ in range(3 if i == 0 else 2)]
    for top_k in (1, 2, 3, 5, 8, 10, 12):
        ch = Chunks(rows)
        hits = await lexical_search(_q(top_k=top_k), ch=ch)
        assert _page(hits) == [(_key(i), 9.0 - i, 0.5) for i in range(min(top_k, 10))]
        assert ch.sent() == ["ranking", "rows"]
        _kind, sql, params = ch.calls[1]
        # The row read returns one row a key, so its limit is the keys it asks for.
        assert ch.ONE_A_KEY in sql and params["limit"] == len(params["keys"])


async def test_a_key_repeated_in_an_overflowing_group_fills_its_places_once() -> None:
    """Twelve keys of one score, two copy rows each, and a page of five: the group runs
    past the ranked keys, and the statement that orders it returns rows. Fails when the
    page repeats a key, holds a key that is not among the group's nearest, or comes back
    short by the repeats: the statement reads spare rows, and each key keeps one."""
    rows = [(_key(i), 5.0, i / 100) for i in range(12) for _ in range(2)]
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=5), ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"] and page.shortlisted
    assert ch.ONE_A_KEY not in ch.calls[1][1]
    assert ch.calls[1][2]["places"] == 5 + CANDIDATE_SPARE_KEYS
    assert _page(page.hits) == [(_key(i), 5.0, i / 100) for i in range(5)]


async def test_a_key_ranked_above_an_overflowing_group_keeps_its_score() -> None:
    """One key holds a row that scores above the tie group and a row that scores inside
    it, the group's nearest; the group runs past the ranked keys. Fails when the row
    the group statement returns for that key replaces the score the ranking gave it:
    the hit would sort inside the group, below chunks it outranks."""
    above = _key(0)
    rows = [(above, 9.0, 0.9), (above, 5.0, 0.0)]
    rows += [(_key(i), 5.0, i / 100) for i in range(1, 41)]
    ch = Chunks(rows)
    page = await lexical_leg.rank(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"] and page.shortlisted
    # The key's second row is the nearest the group statement returns.
    assert ch.calls[1][2]["places"] == 3 + CANDIDATE_SPARE_KEYS
    assert _page(page.hits) == [(above, 9.0, 0.9), (_key(1), 5.0, 0.01), (_key(2), 5.0, 0.02)]


async def test_the_row_read_sends_at_most_64_keys_a_statement() -> None:
    rows = [(_key(i), 1000.0 - i, 0.5) for i in range(200)]
    ch = Chunks(rows)
    hits = await lexical_search(_q(top_k=150), ch=ch)
    assert ch.sent() == ["ranking", "rows", "rows", "rows"]
    assert [len(params["keys"]) for _k, _s, params in ch.calls[1:]] == [64, 64, 22]
    assert _page(hits) == _reference(rows, 150)


async def test_the_copy_distances_are_read_one_statement_at_a_time() -> None:
    """Fails when the copy's distances of a page past one batch are sent at once: a wide
    window would take as many of the process's connections as it has batches, beside
    the row read, which sends one statement at a time."""

    class Counted(Chunks):
        running = peak = 0

        async def query_all(
            self,
            sql: str,
            params: dict[str, Any] | None = None,
            settings: dict[str, Any] | None = None,
        ) -> list[dict[str, Any]]:
            if "loom.chunk_ivf" not in sql or "keys" not in (params or {}):
                return await super().query_all(sql, params, settings)
            self.running += 1
            self.peak = max(self.peak, self.running)
            await asyncio.sleep(0)
            self.running -= 1
            return await super().query_all(sql, params, settings)

    ch = Counted([(_key(i), 1000.0 - i, 0.5) for i in range(200)])
    await lexical_search(_q(top_k=150), ch=ch)
    assert [len(params["keys"]) for params in ch.measured] == [64, 64, 22]
    assert ch.peak == 1


async def test_no_statement_without_tokens_or_statistics() -> None:
    for query in (_q(tokens=[]), _q(avgdl=0.0), _q(idfs=[]), _q(idfs=[1.0, 2.0])):
        ch = Chunks([(_key(0), 1.0, 0.5)])
        assert await lexical_search(query, ch=ch) == []
        assert (await lexical_leg.rank(query, ch=ch)).hits == []
        assert ch.calls == []


async def test_every_statement_of_the_leg_carries_its_scope() -> None:
    """Fails when the ranking, the group statement or the row read drops a term of the
    leg's filters, the org and namespaces first: that statement would read or return
    another tenant's chunk, or one outside the request's filters."""
    from server.knowledge.app.search import _common_where

    q = _q(
        top_k=3,
        shared_only=True,
        tags=["team"],
        since_seconds=60,
        uri_prefixes=["kb://"],
        session_ids=["s"],
        source_classes=["external"],
        formats=["markdown"],
        block_types=["paragraph"],
    )
    ch = Chunks([(_key(i), 5.0, i / 100) for i in range(50)])
    await lexical_leg.rank(q, ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"]
    where, bound = await _common_where(q)
    assert len(where) == 14 and "hidden = 0" in where  # a default search reads no hidden chunk
    for _kind, sql, params in ch.calls:
        for term in where:
            assert " ".join(term.split()) in sql
        assert params["org"] == "o" and params["nss"] == ["ns"] and params["model"] == "m"
        assert all(params[n] == bound[n] for n in bound if n in params and n != "since")


async def test_the_counter_names_how_the_tie_group_was_ordered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(lexical_leg, "_count", counted.append)
    one_score = [(_key(i), 5.0, i / 100) for i in range(40)]
    await lexical_leg.rank(_q(top_k=4), ch=Chunks([(_key(0), 5.0, 0.1)]))
    await lexical_leg.rank(_q(top_k=4), ch=Chunks(one_score[:6]))
    await lexical_leg.rank(_q(top_k=4), ch=Chunks(one_score))
    assert counted == ["none", "rows", "shortlist"]


def test_the_counters_are_recorded_under_their_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a counter's name, unit or attribute differs from the telemetry
    reference, or when a meter that raises fails the search."""
    from opentelemetry import metrics

    made: list[dict[str, Any]] = []
    added: list[tuple[int, dict[str, str] | None]] = []

    class Counter:
        def add(self, amount: int, attributes: dict[str, str] | None) -> None:
            added.append((amount, attributes))

    class Meter:
        def create_counter(self, **kwargs: Any) -> Counter:
            made.append(kwargs)
            return Counter()

    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
    monkeypatch.setattr(metrics, "get_meter", lambda name: Meter())
    lexical_leg._count("rows")
    lexical_leg._count("shortlist")
    assert [m["name"] for m in made] == ["loom.knowledge.lexical_tie_group"]
    assert added == [(1, {"resolution": "rows"}), (1, {"resolution": "shortlist"})]
    # The namespaces each statement ranked, none counted for a statement that ranked
    # none, and the pages returned short.
    lexical_leg._count_ranked("postings", 2)
    lexical_leg._count_ranked("text", 0)
    lexical_leg._count_ranked("text", 1)
    lexical_leg._count_short()
    assert [(m["name"], m["unit"]) for m in made[1:]] == [
        ("loom.knowledge.lexical_rank", "1"),
        ("loom.knowledge.lexical_page_short", "1"),
    ]
    assert added[2:] == [(2, {"method": "postings"}), (1, {"method": "text"}), (1, None)]

    def broken(name: str) -> Any:
        raise RuntimeError("no meter")

    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
    monkeypatch.setattr(metrics, "get_meter", broken)
    lexical_leg._count("none")
    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
