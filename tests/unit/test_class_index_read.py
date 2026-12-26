"""`class_index.nearest`, the read wrapper of the class graphs, and the index rows a write
sends (`class_index.index_rows`).

A defect this fails on: a read of a namespace serving `hnsw` that passes the graph's
candidates to the site with the page's filters dropped, or that keeps a short page while
the graph had more to give: a search that answers fewer rows than the scan would.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.core.vectors.index import class_index, methods
from server.core.vectors.index.classes import CLASS_INDEXES, key_text
from server.core.vectors.index.domain import RESCORING_BOUND_ROWS
from server.settings import settings

BASE = "categories"


def _method(serving: str) -> methods.MethodState:
    return methods.MethodState(
        cls="other",
        scope="",
        configured=serving,  # type: ignore[arg-type]
        serving=serving,  # type: ignore[arg-type]
        phase="ready",
        source="override",
        reason=None,
    )


class _State:
    """A ready graph whose build recorded a small rescoring estimate."""

    def rescored_rows(self) -> int:
        return 100


class _Site:
    """A site's statement: every call recorded, `rows` answered for a keyed read, or the
    next of `pages` for each keyed read in turn."""

    def __init__(self, rows: int = 0, pages: tuple[int, ...] = ()) -> None:
        self.calls: list[tuple[list[Any] | None, int, bool]] = []
        self.rows = rows
        self.pages = list(pages)

    async def __call__(
        self, keys: list[Any] | None, limit: int, *, codes: bool
    ) -> list[dict[str, Any]]:
        self.calls.append((keys, limit, codes))
        kept = self.pages.pop(0) if self.pages and keys is not None else self.rows
        n = limit if keys is None else min(kept, len(keys), limit)
        return [{"name": f"c{i}"} for i in range(n)]


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A namespace serving `hnsw` from a ready graph whose candidate reads are recorded:
    each read answers `found` candidates, each keyed `item_key` when it is set, or raises
    `fails`."""
    seen: dict[str, Any] = {"method": "hnsw", "state": _State(), "found": 0, "counts": []}

    async def method_for(*args: Any, **kwargs: Any) -> methods.MethodState:
        return _method(seen["method"])

    async def servable(*args: Any, **kwargs: Any) -> Any:
        return seen["state"]

    async def candidates(*args: Any, count: int, **kwargs: Any) -> list[dict[str, Any]]:
        seen["counts"].append(count)
        if "fails" in seen:
            raise seen["fails"]
        found = min(seen["found"], count)
        return [
            {"item_key": seen.get("item_key") or key_text(BASE, [f"c{i}"]), "n": 1, "distance": 0.1}
            for i in range(found)
        ]

    monkeypatch.setattr(class_index.methods, "method_for", method_for)
    monkeypatch.setattr(class_index, "_servable_graph", servable)
    monkeypatch.setattr(class_index, "candidates", candidates)
    monkeypatch.setattr(class_index, "switched_off", lambda: False)
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 1000)
    class_index.reset_caches()
    yield seen
    class_index.reset_caches()


async def _nearest(site: _Site, limit: int = 10, **kw: Any) -> list[dict[str, Any]]:
    return await class_index.nearest(
        BASE, "o", "n", model="m", vector=[0.1, 0.2], limit=limit, run=site, **kw
    )


@pytest.mark.parametrize(("serving", "codes"), [("exact", False), ("codes_first", True)])
async def test_a_scope_not_serving_hnsw_is_scanned_once(
    graph: dict[str, Any], serving: str, codes: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(class_index.methods, "class_scan", lambda cls: "codes_first")
    graph["method"] = serving
    site = _Site()
    assert len(await _nearest(site)) == 10
    assert site.calls == [(None, 10, codes)]
    assert graph["counts"] == []


@pytest.mark.parametrize("narrowed", [{"filtered": True}, {"spans_scopes": True}])
async def test_a_read_that_narrows_or_spans_scopes_is_scanned(
    graph: dict[str, Any], narrowed: dict[str, bool]
) -> None:
    site = _Site()
    await _nearest(site, **narrowed)
    assert site.calls == [(None, 10, True)]
    assert graph["counts"] == []


async def test_a_graph_that_cannot_serve_leaves_the_read_to_the_scan(
    graph: dict[str, Any],
) -> None:
    graph["state"] = None
    site = _Site()
    await _nearest(site)
    assert site.calls == [(None, 10, True)]
    assert graph["counts"] == []


async def test_the_graphs_keys_are_read_by_the_sites_statement(graph: dict[str, Any]) -> None:
    graph["found"] = 60
    site = _Site(rows=60)
    rows = await _nearest(site)
    assert len(rows) == 10
    ((keys, limit, codes),) = site.calls
    assert keys == [f"c{i}" for i in range(60)] and limit == 10 and not codes
    assert graph["counts"] == [80]  # 10 rows at the rescore multiplier


async def test_a_short_page_asks_for_more_candidates_up_to_the_ceiling_then_scans(
    graph: dict[str, Any],
) -> None:
    graph["found"] = 10_000
    # Each page keeps a share of its candidates that would fill the page at the ceiling,
    # until the ceiling's page itself is short.
    site = _Site(pages=(1, 4, 9))
    await _nearest(site)
    assert graph["counts"] == [80, 320, 1000]
    assert [c[2] for c in site.calls] == [False, False, False, True]
    assert site.calls[-1] == (None, 10, True)


async def test_a_page_whose_share_the_ceiling_would_leave_short_scans_at_once(
    graph: dict[str, Any],
) -> None:
    """3 rows of 320 candidates: the ceiling's 1,000 would keep about 9 of the 10 asked,
    so the read scans without asking for them."""
    graph["found"] = 10_000
    site = _Site(rows=3)  # the site's filters keep 3 of any candidate set
    await _nearest(site)
    assert graph["counts"] == [80, 320]
    assert [c[2] for c in site.calls] == [False, False, True]
    assert site.calls[-1] == (None, 10, True)


async def test_a_graph_with_no_more_to_give_answers_its_short_page(
    graph: dict[str, Any],
) -> None:
    graph["found"] = 5
    site = _Site(rows=5)
    assert len(await _nearest(site)) == 5
    assert graph["counts"] == [80]
    assert len(site.calls) == 1


async def test_candidates_past_the_reads_distance_complete_the_page(
    graph: dict[str, Any],
) -> None:
    graph["found"] = 10_000
    site = _Site(rows=3)
    assert len(await _nearest(site, max_distance=0.05)) == 3
    assert graph["counts"] == [80]


async def test_a_page_the_site_calls_complete_is_answered(graph: dict[str, Any]) -> None:
    graph["found"] = 10_000
    site = _Site(rows=3)
    assert len(await _nearest(site, enough=lambda rows: len(rows) >= 3)) == 3
    assert graph["counts"] == [80]


async def test_a_page_counted_in_other_units_than_rows_weighs_its_share_in_them(
    graph: dict[str, Any],
) -> None:
    """30 edges of 3 entities, for 10 entities asked: at 320 candidates the ceiling's
    1,000 would keep about 9 entities, so the read scans without asking for them. Counted
    as rows, the 30 edges would answer the first read as complete, with 3 of the 10
    entities."""
    graph["found"] = 10_000
    keyed: list[bool] = []

    async def edges(keys: list[Any] | None, limit: int, *, codes: bool) -> list[dict[str, Any]]:
        keyed.append(keys is not None)
        return [{"entity_text": f"e{i % 3}"} for i in range(30)]

    def entities(rows: list[dict[str, Any]]) -> int:
        return len({r["entity_text"] for r in rows})

    await class_index.nearest(
        BASE, "o", "n", model="m", vector=[0.1, 0.2], limit=10, run=edges, size=entities
    )
    assert graph["counts"] == [80, 320]
    assert keyed == [True, True, False]


async def test_a_failed_graph_read_scans_and_skips_the_scope_for_a_while(
    graph: dict[str, Any],
) -> None:
    graph["fails"] = RuntimeError("graph unreadable")
    site = _Site()
    await _nearest(site)
    assert site.calls == [(None, 10, True)]
    assert (CLASS_INDEXES["other"].index_table, "o", "n", BASE, "") in class_index._skips


@pytest.mark.parametrize("failure", ["key", "keyed read"])
async def test_a_key_that_does_not_decode_or_a_failed_keyed_read_scans_and_skips_the_scope(
    graph: dict[str, Any], failure: str
) -> None:
    """`FF` is the hex of a byte no UTF-8 text holds, so it names no category."""
    graph["found"] = 60
    if failure == "key":
        graph["item_key"] = "FF"
    keyed: list[bool] = []

    async def site(keys: list[Any] | None, limit: int, *, codes: bool) -> list[dict[str, Any]]:
        keyed.append(keys is not None)
        if keys is not None:
            raise RuntimeError("keyed read failed")
        return [{"name": f"c{i}"} for i in range(limit)]

    rows = await class_index.nearest(
        BASE, "o", "n", model="m", vector=[0.1, 0.2], limit=10, run=site
    )
    assert len(rows) == 10
    assert keyed == ([False] if failure == "key" else [True, False])
    assert (CLASS_INDEXES["other"].index_table, "o", "n", BASE, "") in class_index._skips


async def test_a_graph_whose_candidates_would_rescore_past_the_bound_is_not_read(
    graph: dict[str, Any],
) -> None:
    class Wide(_State):
        def rescored_rows(self) -> int:
            return RESCORING_BOUND_ROWS

    graph["state"] = Wide()
    graph["found"] = 10_000
    site = _Site(rows=10_000)
    await _nearest(site)
    assert graph["counts"] == []
    assert site.calls == [(None, 10, True)]


# --- The index rows of a write ---


def _category(**over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "name": "billing",
        "embedding_model": "m",
        "embedding": [0.1, 0.2],
        "embedding_dim": 2,
        "version": 7,
        "updated_at": datetime(2026, 5, 1),
        **over,
    }


def test_a_write_indexes_the_rows_of_its_namespaces_target_model_and_width() -> None:
    targets = {"n": ("m", 2)}
    rows = class_index.index_rows(BASE, [_category()], targets)
    assert rows == [
        {
            "org": "o",
            "namespace": "n",
            "embedding_model": "m",
            "base": BASE,
            "scope": "",
            "item_key": key_text(BASE, ["billing"]),
            "version": 7,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "embedding": [0.1, 0.2],
        }
    ]


@pytest.mark.parametrize(
    "row",
    [
        _category(namespace="other"),  # no index in that namespace
        _category(embedding_model="m2"),  # another model
        _category(embedding=[0.1], embedding_dim=1),  # another width
        _category(embedding=[]),  # no vector
        _category(version=0),  # no version
    ],
)
def test_a_row_the_graph_does_not_serve_writes_no_index_row(row: dict[str, Any]) -> None:
    assert class_index.index_rows(BASE, [row], {"n": ("m", 2)}) == []
