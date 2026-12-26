"""knowledge.search's exact-key leg ranks first and reads rows second: what the ranking
statement names, which statements each case of the page rule sends, and that the page
equals the one a single statement ordered by `(keys matched DESC, distance ASC, key)`
returns (`tests/keys_leg_reference.py`). Most chunks here are hand-built
`(key, keys held, distance)` rows behind a client that answers the leg's three
statements, and the read of the rows' distances from their copy beside the rows', as
ClickHouse does; one case runs the statements on clickhouse-local against
the real `loom.chunks`."""

from __future__ import annotations

import asyncio
import random
import re
from typing import Any

import pytest

from server.core import ch as ch_mod
from server.core.vectors import codes_state
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import knowledge_search, lexical_leg, search_legs
from server.knowledge.app.search import ChunkHit, HybridSearchQuery, _common_where, keys_search
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import lexical
from server.observability import degradations
from server.settings import settings
from tests import keys_leg_reference
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, KeptCH, ddl

Key = tuple[str, str, int, int]
Row = tuple[Key, tuple[str, ...], float]  # key, the keys the chunk holds, distance


def _key(i: int) -> Key:
    return ("ns", f"kb://doc-{i:04d}", 0, 1)


class Chunks:
    """`loom.chunks` as the leg's statements see it: the ranking by `(keys matched DESC,
    key)` cut at its window, the group statement by distance alone (a full tie in the
    reverse of key order, since ClickHouse promises none) and the row read at exact
    keys."""

    def __init__(self, rows: list[Row], *, retired: set[Key] | None = None) -> None:
        self.rows = rows
        self.retired = retired or set()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        # The parameters of each read of the copy's distances.
        self.measured: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        sql = " ".join(sql.split())
        if "FROM loom.chunk_ivf" in sql and "keys" in params:
            # The copy's distances at the keys, read beside the rows (`vector_copy.distances`).
            self.measured.append(params)
            wanted = {tuple(key) for key in params["keys"]}
            return [
                {**self._named(key), "distance": d} for key, _k, d in self.rows if key in wanted
            ]
        asked = params["query_keys"]
        if "{keys:Array(Tuple(" in sql:
            self.calls.append(("rows", sql, params))
            wanted = {tuple(key) for key in params["keys"]}
            return [
                {
                    **self._named(key),
                    "content": key[1],
                    "context": "",
                    "tags": [],
                    "distance": distance,
                    "matched": [k for k in held if k in asked],
                }
                for key, held, distance in self.rows
                if key in wanted and key not in self.retired
            ][: params["limit"]]
        candidates = [(r, n) for r in self.rows if (n := len(set(r[1]) & set(asked)))]
        if "{matched_n:UInt32}" in sql:
            self.calls.append(("group", sql, params))
            tied = [r for r, n in candidates if n == params["matched_n"]]
            tied.sort(key=lambda r: r[0], reverse=True)
            tied.sort(key=lambda r: r[2])
            return [{**self._named(key), "distance": d} for key, _k, d in tied[: params["places"]]]
        self.calls.append(("ranking", sql, params))
        candidates.sort(key=lambda c: (-c[1], c[0][0]))
        return [
            {**self._named(key), "matched_n": n}
            for (key, _held, _d), n in candidates[: params["window"]]
        ]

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
        "keys": ["orders", "events", "users"],
    }
    base.update(overrides)
    return HybridSearchQuery(**base)


def _reference(rows: list[Row], asked: list[str], top_k: int) -> list[tuple[Key, int, float]]:
    """The page one statement ordered by `(keys matched DESC, distance ASC, key)` returns."""
    matched = [(key, len(set(held) & set(asked)), d) for key, held, d in rows]
    return sorted((r for r in matched if r[1]), key=lambda r: (-r[1], r[2], r[0]))[:top_k]


def _page(hits: list[ChunkHit]) -> list[tuple[Key, int, float]]:
    return [
        ((h.namespace, h.source_uri, h.chunk_idx, h.doc_version), len(h.keys_matched), h.distance)
        for h in hits
    ]


async def test_the_ranking_statement_names_no_vector_and_no_text() -> None:
    """Fails when the ranking reads the vector or the text of every chunk that holds a
    query key: it selects the key and the number of query keys held, and orders by that
    number, then by key. The query's vector is not sent with it."""
    ch = Chunks([(_key(i), ("orders",), 0.5) for i in range(3)])
    await keys_search(_q(keys=["orders", "Orders"]), ch=ch)
    kind, sql, params = ch.calls[0]
    assert kind == "ranking"
    assert not re.search(
        r"\b(embedding|content|context|content_lc|context_lc|cosineDistance|tags)\b", sql
    )
    assert sql.startswith(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "length(arrayIntersect(keys, {query_keys:Array(String)})) AS matched_n "
        "FROM loom.chunks WHERE org = {org:String}"
    )
    # One row a key, after the order and before the window's cut.
    assert sql.endswith(
        "AND hasAny(keys, {query_keys:Array(String)}) "
        "ORDER BY matched_n DESC, namespace, source_uri, chunk_idx, doc_version "
        "LIMIT 1 BY namespace, source_uri, chunk_idx, doc_version LIMIT {window:UInt32}"
    )
    # Twice the page, so a tie group that ends inside it is ordered by exact distance.
    assert params["window"] == 10 and params["query_keys"] == ["orders", "Orders"]
    assert "q" not in params and "top_k" not in params
    # The row read returns the hit columns and the keys matched, and the exact distance
    # is read from the copy rows beside it.
    kind, sql, params = ch.calls[1]
    assert kind == "rows" and len(ch.calls) == 2
    assert "arrayIntersect(keys, {query_keys:Array(String)}) AS matched FROM loom.chunks" in sql
    assert "q" not in params and len(params["keys"]) == 3
    [measured] = ch.measured
    assert measured["q"] == [0.1] * 4 and len(measured["keys"]) == 3


async def test_a_hit_carries_its_row_its_distance_and_the_keys_it_holds() -> None:
    """Fails when a hit of the leg loses a field the single statement gave it: its
    score is its similarity, it has no lexical score for fusion to count, and it names
    the query's keys its chunk holds. A chunk retired between the ranking and the row
    read is dropped, and no query key sends no statement."""
    rows = [
        (_key(0), ("orders", "events"), 0.4),
        (_key(1), ("orders",), 0.1),
        (_key(2), ("users", "other"), 0.3),
        (_key(3), ("other",), 0.0),
    ]
    ch = Chunks(rows, retired={_key(2)})
    hits = await keys_search(_q(), ch=ch)
    assert ch.sent() == ["ranking", "rows"]
    assert [(h.source_uri, h.keys_matched, h.distance) for h in hits] == [
        (_key(0)[1], ("orders", "events"), 0.4),
        (_key(1)[1], ("orders",), 0.1),
    ]
    assert all(h.score == 1.0 - h.distance and h.lexical_score == 0.0 for h in hits)
    assert not any(h.unread for h in hits) and hits[0].content == _key(0)[1]
    ch = Chunks(rows)
    assert await keys_search(_q(keys=[]), ch=ch) == [] and ch.calls == []


async def test_a_group_past_the_window_is_ordered_by_one_group_statement() -> None:
    """Fails when a tie group larger than the ranked rows is cut in key order, or its
    vectors are read for every row: one statement orders the group by a bare distance
    for the places it fills, and only the page's rows are read."""
    top = [(_key(0), ("orders", "events"), 0.9)]
    tied = [(_key(i), ("orders",), 1.0 - i / 1000) for i in range(1, 400)]  # the last are nearest
    ch = Chunks([*top, *tied])
    page = await lexical_leg.keys_page(_q(top_k=4), ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"] and page.shortlisted
    _kind, sql, params = ch.calls[1]
    assert (params["matched_n"], params["places"]) == (1, 3 + CANDIDATE_SPARE_KEYS)
    # The group's copy rows are ranked, among the keys of the chunks the group selects.
    assert sql.startswith(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance FROM loom.chunk_ivf WHERE"
    )
    assert (
        "AND hasAny(keys, {query_keys:Array(String)}) "
        "AND length(arrayIntersect(keys, {query_keys:Array(String)})) = {matched_n:UInt32}) "
        # One ascending sort key that is the bare distance: the shape the compact-code
        # read serves. A second key would read every candidate's vector.
        "ORDER BY distance ASC LIMIT {places:UInt32}"
    ) in sql
    assert not re.search(r"\b(content|context)\b", sql)
    assert len(ch.calls[2][2]["keys"]) == 4
    assert [h.source_uri for h in page.hits] == [_key(i)[1] for i in (0, 399, 398, 397)]


async def test_a_full_tie_returns_in_key_order() -> None:
    """Fails when chunks of one count and one distance return in the order a statement
    happened to produce them: they fill their places in key order."""
    rows = [(_key(i), ("orders",), 0.25) for i in range(7)]
    random.Random(7).shuffle(rows)
    page = await lexical_leg.keys_page(_q(top_k=4), ch=Chunks(rows))
    assert [h.source_uri for h in page.hits] == [_key(i)[1] for i in range(4)]
    many = [(_key(i), ("orders",), 0.25) for i in range(40)]
    page = await lexical_leg.keys_page(_q(top_k=4), ch=Chunks(many))
    assert page.shortlisted and len(page.hits) == 4
    assert [h.source_uri for h in page.hits] == sorted(h.source_uri for h in page.hits)


@pytest.mark.parametrize("seed", range(40))
async def test_at_most_one_group_statement_is_issued(seed: int) -> None:
    """Fails when some mix of query keys, group sizes and page sizes sends a second
    ranking or a second group statement, or returns another page than one statement
    ordered by `(keys matched DESC, distance ASC, key)`. Distances are distinct, so that
    order is total and a group of any size has one right answer."""
    rng = random.Random(seed)
    asked = [f"key_{i}" for i in range(rng.choice((1, 2, 3, 8, 32)))]
    n, top_k = rng.randrange(0, 90), rng.randrange(1, 12)
    distances = rng.sample(range(10_000), n)
    most = rng.choice((1, 2, len(asked)))
    rows: list[Row] = [
        (
            _key(i),
            (*rng.sample(asked, rng.randrange(0, min(most, len(asked)) + 1)), "other"),
            distances[i] / 10_000,
        )
        for i in range(n)
    ]
    ch = Chunks(rows)
    page = await lexical_leg.keys_page(_q(top_k=top_k, keys=asked), ch=ch)
    assert _page(page.hits) == _reference(rows, asked, top_k)
    assert ch.sent()[0] == "ranking" and ch.sent().count("ranking") == 1
    assert ch.sent().count("group") <= 1
    assert page.shortlisted is ("group" in ch.sent())
    assert all(params["query_keys"] == asked for _kind, _sql, params in ch.calls)


async def test_every_statement_of_the_leg_carries_its_scope() -> None:
    """Fails when the ranking, the group statement or the row read drops a term of the
    leg's filters, the org and namespaces first: that statement would read or return
    another tenant's chunk, or one outside the request's filters."""
    q = _q(
        top_k=3,
        shared_only=True,
        tags=["team"],
        since_seconds=60,
        uri_prefixes=["kb://"],
        session_ids=["s"],
        source_classes=["external"],
        formats=["sql"],
        block_types=["sql_statement"],
    )
    ch = Chunks([(_key(i), ("orders",), i / 100) for i in range(50)])
    await lexical_leg.keys_page(q, ch=ch)
    assert ch.sent() == ["ranking", "group", "rows"]
    where, bound = await _common_where(q)
    assert len(where) == 14
    for _kind, sql, params in ch.calls:
        for term in where:
            assert " ".join(term.split()) in sql
        assert params["org"] == "o" and params["nss"] == ["ns"] and params["model"] == "m"
        assert all(params[n] == bound[n] for n in bound if n in params and n != "since")


async def test_the_group_statement_sizes_its_short_list_from_the_leg_s_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the short list of the compact-code read shrinks with the places the
    group fills, or grows with the spare rows a ranking of the copy reads past them:
    three places of a page of twenty are cut from the 200 rows that twenty places are,
    and one place of a page of 300 from 1,000, the cap of 1,000 rows a place."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    monkeypatch.setattr(codes_state, "codes_apply", lambda table, column: True)
    sent: list[tuple[str, int]] = []

    class Recorder:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append((" ".join(sql.split()), params["places"]))
            return []

    for places, page_rows in ((3, 20), (20, 20), (1, 300), (4, 4)):
        await lexical.keys_tie_group(
            Recorder(), ["org = {org:String}"], {}, matched_n=1, places=places, page_rows=page_rows
        )
    # The rows ClickHouse rescores: the statement's LIMIT times its multiplier. A page of
    # four rows asks 40, below the read's own floor of 90 rows.
    rescored = [
        int(limit * float(re.findall(r"vector_search_index_fetch_multiplier = ([0-9.]+),", sql)[0]))
        for sql, limit in sent
    ]
    assert rescored == [200, 200, 1000, 90]
    assert all(sql.endswith("vector_search_use_quantized_codes = 1") for sql, _ in sent)


async def test_the_group_statement_rescores_no_fewer_rows_than_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the multiplier falls below 1: one place of a page of one asks a short
    list of 10 rows, and the statement's LIMIT is that place and its 10 spare rows, so
    with no floor of the deployment's own the read still rescores all 11."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    monkeypatch.setattr(settings, "vector_search_quantized_min_shortlist", 0)
    monkeypatch.setattr(codes_state, "codes_apply", lambda table, column: True)
    sent: list[tuple[str, int]] = []

    class Recorder:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append((" ".join(sql.split()), params["places"]))
            return []

    await lexical.keys_tie_group(
        Recorder(), ["org = {org:String}"], {}, matched_n=1, places=1, page_rows=1
    )
    ((sql, limit),) = sent
    multiplier = float(re.findall(r"vector_search_index_fetch_multiplier = ([0-9.]+),", sql)[0])
    assert (limit, int(limit * multiplier)) == (11, 11)


class _NoRows:
    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return []


class _Embedder:
    model_name = "fake"

    async def embed(self, text: str) -> list[float]:
        return [0.5]


async def _answer(monkeypatch: pytest.MonkeyPatch, rows: list[Row], top_k: int) -> Any:
    """`knowledge.search` for the one key `orders_daily` over `rows`: the exact-key leg
    runs as it is, the other two legs find nothing, and no provider is called."""

    async def no_hits(q: Any, **kw: Any) -> list[ChunkHit]:
        return []

    async def cold(ch: Any, **asked: Any) -> tuple[float, list[float]]:
        return 0.0, []

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return names

    async def every_pass(input: Any, namespaces: list[str], run: Any, **_kw: Any) -> Any:
        return await run(namespaces)

    table = Chunks(rows)
    degradations.begin()
    monkeypatch.setattr(knowledge_search, "get_embedder", _Embedder)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)
    monkeypatch.setattr(knowledge_search, "_search_private_first", every_pass)
    monkeypatch.setattr(ch_mod, "get_client", _NoRows)
    monkeypatch.setattr(lexical_leg, "_default_client", lambda: table)
    monkeypatch.setattr(search_legs.search, "hybrid_search", no_hits)
    monkeypatch.setattr(knowledge_bm25, "lexical_stats", cold)
    return await knowledge_search.handle_knowledge_search(
        KnowledgeSearchInput(
            org="o", namespace="ns", query="orders_daily", top_k=top_k, collapse_sections=False
        )
    )


async def test_a_shortlisted_group_is_counted_and_named_in_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of 20 over 50 chunks that hold the query's one key: more than the 40 the
    ranking returns, so the group statement fills the page. Fails when the counter does
    not say how the tie group was ordered, when the answer does not name the leg whose
    short list chose the page's rows, or names it for a group that was read whole."""
    from opentelemetry import metrics

    added: list[tuple[str, int, dict[str, str] | None]] = []

    class Meter:
        def create_counter(self, **made: Any) -> Any:
            assert made["unit"] == "1" and "none|rows|shortlist" in made["description"]

            class Counter:
                def add(self, amount: int, attributes: dict[str, str] | None) -> None:
                    added.append((made["name"], amount, attributes))

            return Counter()

    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
    monkeypatch.setattr(metrics, "get_meter", lambda name: Meter())
    tied = [(_key(i), ("orders_daily",), 0.9 - i / 100) for i in range(50)]
    out = await _answer(monkeypatch, tied, top_k=5)
    assert out.tie_shortlisted_legs == ["keys"] and out.lexical_methods == []
    assert [hit.source_uri for hit in out.results] == [_key(i)[1] for i in range(49, 44, -1)]
    assert out.results[0].keys_matched == ["orders_daily"]

    whole = await _answer(monkeypatch, tied[:30], top_k=5)
    assert whole.tie_shortlisted_legs == []
    assert [hit.source_uri for hit in whole.results] == [_key(i)[1] for i in range(29, 24, -1)]
    assert added == [
        ("loom.knowledge.keys_tie_group", 1, {"resolution": "shortlist"}),
        ("loom.knowledge.keys_tie_group", 1, {"resolution": "rows"}),
    ]
    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})


# ---- the statements on clickhouse-local ------------------------------------------------

MODEL = "embed-a"
ASKED = ["orders", "events", "users"]
# How many of the query's keys each chunk holds, by its number: three chunks hold all
# three, five hold two, forty hold one and four hold none.
_HELD = "multiIf(number < 3, 3, number < 8, 2, number < 48, 1, 0)"


def _vector(phase: float) -> str:
    return f"arrayMap(i -> toFloat32(sin({phase} + i * 0.37)), range(3072))"


@pytest.fixture(scope="module")
def chunks(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    kept = KeptCH(
        tmp_path_factory.mktemp("keys-leg"),
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_ivf"),
    )
    asyncio.run(
        kept.execute(
            "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
            "doc_version, embedding_model, embedding_dim, embedding, keys, chunk_metadata) "
            "SELECT 'o', 'ns', concat('repo://schema/', leftPad(toString(number), 3, '0')), 0, "
            "concat('CREATE TABLE t', toString(number)), 'Schema', 7, {model:String}, 3072, "
            f"{_vector('number * 0.731')}, "
            f"arrayConcat(arraySlice({{asked:Array(String)}}, 1, {_HELD}), ['other']), "
            """'{"block_type": "sql_statement", "format": "sql", "revision": 2}' """
            "FROM numbers(52)",
            {"model": MODEL, "asked": ASKED},
        )
    )
    asyncio.run(kept.execute(COPIED_CHUNKS))
    return kept


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_groups_and_their_order_equal_the_old_statement_s(
    chunks: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunks that hold three, two and one of the query's keys, in groups of 3, 5 and
    40, and four that hold none. Fails when a page whose cut falls between two groups,
    inside a group that ends within the ranked rows, or inside one that runs past them
    differs from the single statement's in a row, its order, a distance, the keys it
    matched or a hit column."""
    resolutions: list[str] = []
    monkeypatch.setattr(lexical_leg, "_count_keys", resolutions.append)
    (row,) = asyncio.run(chunks.query_all(f"SELECT {_vector('2.2')} AS v"))
    vector = [float(v) for v in row["v"]]
    for top_k, resolution in (
        (2, "rows"),  # inside the group of three
        (3, "none"),  # between two groups
        (5, "rows"),  # inside the group of five, which ends within the ten ranked
        (8, "none"),
        (10, "shortlist"),  # inside the group of forty, which runs past the twenty ranked
        (20, "shortlist"),
        (30, "rows"),  # the ranking returns all 48 candidates: the group ends with them
        (60, "none"),
    ):
        q = HybridSearchQuery(
            org="o",
            namespaces=("ns",),
            embedding_model=MODEL,
            query_vec=vector,
            top_k=top_k,
            keys=ASKED,
        )
        page = asyncio.run(lexical_leg.keys_page(q, ch=chunks))
        assert page.hits == asyncio.run(keys_leg_reference.page(q, ch=chunks)), top_k
        assert len(page.hits) == min(top_k, 48) and resolutions[-1] == resolution, top_k
        assert page.shortlisted is (resolution == "shortlist")
    assert {len(h.keys_matched) for h in page.hits} == {1, 2, 3}
    assert (page.hits[0].block_type, page.hits[0].revision, page.hits[0].doc_version) == (
        "sql_statement",
        2,
        7,
    )
