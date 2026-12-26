# ruff: noqa: F811 — the `written` and `private_written` fixtures are imported from test_read_receipts and named in signatures
"""Read receipts of live legs: each leg an answer served from leaves a row of its operation
with the digest of its call and the size of its result, and a row for each hit it served,
never a parameter or a returned value."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_work
from server.core.read_envelope import LegCoverage
from server.live.domain import digests
from server.live.domain.model import LegResult, LiveItem
from server.memory.app import after_write
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import (
    LIVE_ITEM,
    LIVE_OP,
    LOCATOR_MAX,
    MEMORY,
    Item,
    live_receipt_items,
    receipts,
)
from tests.unit._search_plan import SEARCHED
from tests.unit.test_read_receipts import (  # noqa: F401 — fixture reuse
    _INPUT,
    _budgeted,
    _op,
    _run,
    private_written,
    written,
)

_PARAMS = {"region": "eu-west", "customer": "acme-0042"}


def _leg(
    operation_id: str = "orders_by_region",
    params: dict[str, Any] | None = None,
    *,
    state: Any = "searched",
    registration_id: str = "reg-1",
    rows: int = 2,
    size: int = 180,
    locators: tuple[str, ...] = (),
) -> LegResult:
    return LegResult(
        id="call-1",
        namespace="team",
        registration_id=registration_id,
        source_name="warehouse",
        engine="clickhouse",
        operation_id=operation_id,
        credential_mode="service",
        state=state,
        reason=None,
        rows=rows,
        bytes=size,
        locators=locators,
        params_digest=digests.params_digest(params or _PARAMS),
        digest=digests.op_digest(operation_id, params or _PARAMS),
    )


def _fields(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        row[c]
        for c in (
            "kind",
            "namespace",
            "item_key",
            "version",
            "source_id",
            "leg",
            "credential_mode",
            "op_digest",
            "rows",
            "bytes",
        )
    )


def _rows(batches: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [row for rows in batches for row in rows]


# ----------------------------------------------------------------------------- items


def test_a_leg_is_one_item_of_its_operation_and_one_for_each_hit() -> None:
    leg = _leg(locators=("team/warehouse/a", "team/warehouse/b"), rows=2)
    live = {"source_id": "reg-1", "leg": "live", "credential_mode": "service"}
    assert live_receipt_items([leg]) == [
        Item(
            LIVE_OP, "team", "orders_by_region", 0, op_digest=leg.digest, rows=2, bytes=180, **live
        ),
        Item(LIVE_ITEM, "team", "team/warehouse/a", 0, op_digest=leg.digest, **live),
        Item(LIVE_ITEM, "team", "team/warehouse/b", 0, op_digest=leg.digest, **live),
    ]


def test_no_item_holds_a_parameter_value() -> None:
    items = live_receipt_items([_leg(locators=("team/warehouse/a",))])
    stored = " ".join(str(value) for item in items for value in item)
    assert not any(value in stored for value in _PARAMS.values())


@pytest.mark.parametrize("state", ["refused", "skipped", "cut_off", "unavailable"])
def test_a_leg_that_answered_nothing_has_no_item(state: str) -> None:
    assert live_receipt_items([_leg(state=state, rows=0, size=0)]) == []


def test_a_locator_past_the_bound_is_kept_as_its_digest() -> None:
    long = "team/warehouse/" + "x" * 2000
    key = live_receipt_items([_leg(locators=(long, "x" * LOCATOR_MAX))])[1].key
    assert key.startswith("sha256:") and len(key) == len("sha256:") + 64
    assert live_receipt_items([_leg(locators=("x" * LOCATOR_MAX,))])[1].key == "x" * LOCATOR_MAX


def test_a_locator_with_a_lone_surrogate_is_stored_encodable() -> None:
    key = live_receipt_items([_leg(locators=("team/warehouse/\ud800",))])[1].key
    assert key.encode() == b"team/warehouse/?"


def test_two_calls_of_one_operation_and_two_sources_searches_stay_apart() -> None:
    """The digest keeps apart two calls of one operation with other parameters, and the
    source two searches of sources that share a namespace, whose operation is ''."""
    calls = [_leg(params={"region": "eu"}), _leg(params={"region": "us"}), _leg()]
    searches = [
        _leg("", registration_id="reg-1", rows=0),
        _leg("", registration_id="reg-2", rows=0),
    ]
    served = receipts(live_receipt_items([*calls, calls[0], *searches]), {})
    assert len(served) == 5
    assert {item.source_id for item, _ in served if item.key == ""} == {"reg-1", "reg-2"}


def test_a_leg_the_hit_budget_trimmed_counts_only_the_hits_it_served() -> None:
    """Four sources asked for 4 hits each under a budget of 10: the third serves 2 of its
    4 and its row counts those 2 and their bytes; the fourth, displaced whole, served
    nothing and counts nothing."""
    from server.knowledge.app import live_search
    from server.knowledge.app.live_provider_search import LiveProviderHit

    names = ("a", "b", "c", "d")
    # 4 + 11 bytes a hit: its title and its text.
    hits = {
        name: tuple(
            LiveProviderHit(f"{name}-{i}", "Plan", "https://example.com", "notion", "x" * 11)
            for i in range(4)
        )
        for name in names
    }
    # Each leg's items as its runner gives them, one a hit.
    leg_items = {
        name: tuple(
            LiveItem(hit.id, hit.title, hit.url, "notion", hit.content, f"team/{name}/{hit.id}")
            for hit in hits[name]
        )
        for name in names
    }
    legs = [
        replace(
            _leg("", registration_id=f"reg-{name}", rows=4, size=60),
            id=f"live:team/{name}",
            items=leg_items[name],
            locators=tuple(item.locator for item in leg_items[name]),
        )
        for name in names
    ]
    parts = {
        leg.id: live_search.Contribution(
            SimpleNamespace(),  # type: ignore[arg-type]
            hits[name],
            None,
            leg.id,
            principal="p-asker",
        )
        for name, leg in zip(names, legs, strict=True)
    }
    _, served = live_search._fill(legs, parts, 10, named=False)
    items = live_receipt_items(served)
    assert [(i.source_id, i.rows, i.bytes) for i in items if i.kind == LIVE_OP] == [
        ("reg-a", 4, 60),
        ("reg-b", 4, 60),
        ("reg-c", 2, 30),
        ("reg-d", 0, 0),
    ]
    assert [i.key for i in items if i.kind == LIVE_ITEM and i.source_id == "reg-c"] == [
        "team/c/c-0",
        "team/c/c-1",
    ]


# --------------------------------------------------------------------------- the wrapper


def test_an_answer_that_names_its_live_legs_writes_a_row_for_each_call(
    written: list[list[dict[str, Any]]],
) -> None:
    """Two calls of one operation with different parameters: two rows, each with its own
    digest and the size its call returned."""
    eu = _leg(params={"region": "eu"}, rows=3, size=120)
    us = _leg(params={"region": "us"}, rows=1, size=40)

    async def handler(_input: Any) -> Any:
        return SimpleNamespace(_live_legs=(eu, us))

    _run(rr.records_receipts(lambda _i, _o: [])(handler))
    assert [_fields(row) for row in _rows(written)] == [
        (LIVE_OP, "team", "orders_by_region", 0, "reg-1", "live", "service", eu.digest, 3, 120),
        (LIVE_OP, "team", "orders_by_region", 0, "reg-1", "live", "service", us.digest, 1, 40),
    ]
    assert eu.digest != us.digest


def test_live_rows_join_the_noted_rows_of_a_key_lookup(
    written: list[list[dict[str, Any]]],
) -> None:
    leg = _leg(locators=("team/warehouse/a",))

    async def handler(_input: Any) -> Any:
        rr.note_memory("n", "k", version=3)
        return SimpleNamespace(_live_legs=(leg,))

    _run(rr.records_receipts()(handler))
    assert sorted((row["kind"], row["item_key"]) for row in _rows(written)) == [
        (LIVE_ITEM, "team/warehouse/a"),
        (LIVE_OP, "orders_by_region"),
        (MEMORY, "k"),
    ]


def test_a_refusal_that_offers_a_proven_query_receipts_its_record(
    written: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `sql_refused` rewrite offers a proven-query record whose read leaves
    no receipt: the record is named in its live source's namespace at the version its
    read noted, and its key goes to the exposure ledger."""
    from server.live.api.models import LiveCallResult, LiveCallSource, LiveQueryOutput
    from server.live.app import proven
    from server.memory.app import exposure_ledger
    from server.memory.store.rows import MemoryRow
    from tests.unit._proven_rows import NS, proven_value, source_row

    key = f"proven_query:orders:{'a' * 12}:{'b' * 12}"
    record = MemoryRow(
        memory_id="51c3cdf5-7ea2-4b79-9d34-a6b5d7a9a2b2",
        org="acme",
        namespace=NS,
        agent="-",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="proven_query",
        value=proven_value(),
        confidence=1.0,
        version=42,
        pinned=False,
        created_at=datetime(2026, 11, 2),
        expires_at=None,
    )

    async def example_keys(*_: Any, **__: Any) -> list[str]:
        return [key]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [record]

    exposed: list[dict[str, Any]] = []
    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    monkeypatch.setattr(exposure_ledger, "record_exposure", lambda **kw: exposed.append(kw))
    source = LiveCallSource(
        namespace=NS, name="orders", engine="clickhouse", credential_mode="service"
    )

    async def handler(_input: Any) -> Any:
        offered = await proven.examples(source_row(), ["shop.orders"])
        rewrite = {"proven_queries": [q.model_dump(mode="json") for _, q in offered]}
        proven.note_served(source_row(), offered, rewrite)
        refused = LiveCallResult(
            id="c0",
            op=f"{NS}/orders",
            source=source,
            status="refused",
            reason="sql_refused",
            generated=True,
            rewrite=rewrite,
        )
        return LiveQueryOutput(request_id="r", calls=[refused])

    _run(rr.records_receipts(rr.live_query_items)(handler))
    assert [(r["kind"], r["namespace"], r["item_key"], r["version"]) for r in _rows(written)] == [
        (MEMORY, NS, key, 42)
    ]
    assert [(e["operation"], e["namespace"], e["keys"]) for e in exposed] == [
        ("live.query", NS, [key])
    ]


def test_live_rows_of_a_request_that_read_a_mirror_go_to_the_private_store(
    written: list[list[dict[str, Any]]], private_written: list[list[dict[str, Any]]]
) -> None:
    """A connected source's search marks its request: every row of the answer, its live
    rows with them, goes to the private store."""

    async def handler(_input: Any) -> Any:
        assert request_work.mark_mirrored()
        return SimpleNamespace(_live_legs=(_leg(locators=("team/warehouse/a",)),))

    async def _go() -> None:
        with request_work.bind(request_work.RequestWork()):
            await rr.records_receipts(lambda _i, _o: [])(handler)(_INPUT)
        await after_write.drain()

    asyncio.run(_go())
    assert written == []
    assert [row["kind"] for row in _rows(private_written)] == [LIVE_OP, LIVE_ITEM]


def _searched_live(sources: dict[str, int]) -> Any:
    """A `search.query` answer whose live list holds, in order, the hits of each source in
    `sources` (name: hit count), each source's leg naming its hits."""
    from server.memory.api.models_loom_search import SearchOutput

    hits = [(name, i) for name, n in sources.items() for i in range(n)]
    out = SearchOutput.model_validate(
        {
            "coverage": SEARCHED,
            "live": {
                "results": [
                    {
                        "id": f"{name}-{i}",
                        "title": "Plan",
                        "url": f"https://example.com/{name}-{i}",
                        "provider": "notion",
                        "content": "x" * 10,
                        "source": {"namespace": "team", "name": name},
                    }
                    for name, i in hits
                ]
            },
        }
    )
    items = {
        name: tuple(
            LiveItem(
                id=f"{name}-{i}",
                title="Plan",
                url=f"https://example.com/{name}-{i}",
                kind="notion",
                content="x" * 10,
                locator=f"team/{name}/{name}-{i}",
            )
            for i in range(n)
        )
        for name, n in sources.items()
    }
    out._live_legs = tuple(
        replace(
            _leg("", registration_id=f"reg-{name}", rows=n, size=14 * n),
            id=f"live:team/{name}",
            items=items[name],
            locators=tuple(item.locator for item in items[name]),
        )
        for name, n in sources.items()
    )
    return out


def test_a_cut_that_leaves_out_live_hits_records_none_of_them(
    written: list[list[dict[str, Any]]],
) -> None:
    """A reply cut to 3 of its 6 live hits, the first source's 4 then the second's 2:
    only the 3 it kept have a row; each leg keeps its own, counting the hits the reply
    served and their bytes, as a leg the hit budget displaced does."""
    from server.memory.api.models_loom_search import SearchInput

    out = _searched_live({"plans": 4, "notes": 2})
    wire = out.model_dump(mode="json")["live"]["results"]
    op = _op(lambda: None, out, rr.search_query_items)

    async def go() -> None:
        await op(SearchInput(org="o", namespace="team", query="q"))
        await rr.flush_deferred(
            {"live": {"results": wire[:3]}, "truncated": True},
            dropped=wire[3:],
            kept={"live.results": (0, 3, 6)},
        )

    _budgeted(go)
    rows = _rows(written)
    assert [row["item_key"] for row in rows if row["kind"] == LIVE_ITEM] == [
        "team/plans/plans-0",
        "team/plans/plans-1",
        "team/plans/plans-2",
    ]
    assert [
        (row["source_id"], row["rows"], row["bytes"]) for row in rows if row["kind"] == LIVE_OP
    ] == [("reg-plans", 3, 42), ("reg-notes", 0, 0)]
    assert [len(leg.locators) for leg in out._live_legs] == [4, 2], "the answer is unchanged"


def test_live_legs_are_cut_by_position_only_when_they_name_every_live_hit() -> None:
    """Legs that name the live list's hits one for one are cut with it; legs that name
    another count are no view of it and are left whole."""
    out = _searched_live({"plans": 4, "notes": 2})
    assert rr._kept_view(out, {"live.results": (0, 3, 6)})._live_legs[1].locators == ()
    out._live_legs = out._live_legs[:1]
    assert rr._kept_view(out, {"live.results": (0, 3, 6)})._live_legs == out._live_legs


# ------------------------------------------------------------- the answers that carry legs


def test_search_query_keeps_the_legs_its_live_section_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live section's legs ride the payload to the answer (`_live_legs`), off the
    wire, and only when the section served."""
    from server.memory.app.loom_search import fanout
    from server.memory.app.loom_search.sections import SectionResult

    leg = _leg(locators=("team/warehouse/a",))
    plan = SimpleNamespace()
    for state, kept in (("searched", (leg,)), ("unavailable", None)):
        section = SectionResult(
            "live", None, LegCoverage(leg="live", state=state), live_legs=(leg,)
        )
        payload: dict[str, Any] = {}
        monkeypatch.setattr(fanout, "_unserved", lambda _plan, _section: {"results": []})
        fanout._serve_the_others(plan, {"live": section}, payload)  # type: ignore[arg-type]
        assert payload.get(fanout.SERVED_LIVE_LEGS) == kept


def test_search_query_answers_the_served_legs_off_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import handler
    from tests.unit._search_plan import SEARCHED, plan_of

    leg = _leg()

    async def build_plan(input: SearchInput, **_: Any) -> Any:
        # A plan of what is held now (no instants), with no named set of namespaces.
        return plan_of(input)

    async def sections(_plan: Any, _deadline: Any) -> tuple[dict[str, Any], Any]:
        return {"memory": {"results": []}, handler.SERVED_LIVE_LEGS: (leg,)}, SEARCHED

    monkeypatch.setattr(handler, "build_plan", build_plan)
    monkeypatch.setattr(handler, "search_sections", sections)
    monkeypatch.setattr(handler, "_record_gap_miss", lambda *_a: None)
    monkeypatch.setattr(handler, "finish_coverage", lambda cov, **_kw: cov)
    out = asyncio.run(handler.handle_search(SearchInput(org="o", namespace="n", query="q")))
    assert out._live_legs == (leg,)
    assert "_live_legs" not in out.model_dump(mode="json")


def test_the_live_section_hands_on_the_legs_as_served(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import live_search
    from server.memory.app.loom_search.fanout import _LiveSection

    served = _leg("", rows=0, locators=())

    async def search(*_a: Any, **_kw: Any) -> Any:
        return live_search.LiveResult((), 0.0, legs=(served,))

    async def publish(result: Any) -> Any:
        return result

    monkeypatch.setattr(live_search, "search", search)
    monkeypatch.setattr(live_search, "publish", publish)
    plan = SimpleNamespace(
        namespaces=["team"],
        repo_namespace="",
        org="o",
        query="q",
        top_k=5,
        selection=None,
        live_deadline_s=1.0,
        input=SimpleNamespace(bodies="none"),
    )
    result = asyncio.run(_LiveSection().run(plan))  # type: ignore[arg-type]
    assert result.live_legs == (served,)
