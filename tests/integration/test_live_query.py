# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`live.query` runs approved operations on a registered ClickHouse, against real users on
the test's own server, through the real HTTP router in this process: calls answer in
request order with their rows; a value is a bound parameter that matches only itself and
runs the same statement shape; every statement is tagged in the target's query log with
the request, and one request id sent twice at once runs statements of distinct ids; a
refused parameter, or a call in a namespace its audience does not read, sends nothing; a
source error, even after rows, answers fixed words; a call past its deadline is cut; and
targets that never answer hold no thread Loom's own ClickHouse reads need."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any

import aiohttp
import pytest
import pytest_asyncio

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    host,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import ch_target
from tests.integration.test_live_registration_ready import _approved, _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

# Operations beside the fixture spec's: one that fails after many rows streamed (the
# golden check reads none, and the user's blocks are small, so rows arrive first and its
# max_result_rows is never passed), one that sleeps past a short deadline, and one that
# reads exact decimals and times.
_EXTRA_OPS = [
    {
        "id": "fails_late",
        "title": "Numbers up to a failure",
        "description": "Numbers, failing past a bound.",
        "sql": "SELECT number, throwIf(number = 90000, 'zq-boundary-hit') AS x FROM numbers(100000)",
        "columns": [{"name": "number", "type": "UInt64"}, {"name": "x", "type": "UInt8"}],
    },
    {
        "id": "slow",
        "title": "Numbers, slowly",
        "description": "Three numbers, each after a pause.",
        "sql": "SELECT number, sleepEachRow({pause:Float64}) AS slept FROM numbers(3)",
        "params": [{"name": "pause", "type": "float", "required": True, "min": 0, "max": 1}],
        "columns": [{"name": "number", "type": "UInt64"}, {"name": "slept", "type": "UInt8"}],
        "golden_params": {"pause": 0.0},
    },
    {
        "id": "amount",
        "kind": "get",
        "title": "One error's amount",
        "description": "The amount and time of the error event with an id.",
        "sql": "SELECT id, amount, ts FROM errors WHERE id = {id:UInt64}",
        "params": [{"name": "id", "type": "int", "required": True, "min": 0}],
        "columns": [
            {"name": "id", "type": "UInt64"},
            {"name": "amount", "type": "Decimal(18, 4)"},
            {"name": "ts", "type": "DateTime64(3, 'UTC')"},
        ],
        "golden_params": {"id": 1},
    },
]


async def _source(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str, dict[str, Any]]:
    """An approved source over the run's error events: (org, viewer token, user)."""
    org, admin, user = await _registered(served, mint, targets, "readonly_one")
    db = targets.database
    targets.ch.command(f"ALTER TABLE {db}.errors ADD COLUMN amount Decimal(18, 4) DEFAULT 0")
    targets.ch.command(
        f"INSERT INTO {db}.errors (id, ts, service, level, message, amount) VALUES "
        "(1, '2026-01-01 00:00:00.250', 'api', 'error', 'timeout talking to db', 12.5), "
        "(2, '2026-01-01 00:00:01', 'web', 'error', 'bad gateway', 0.0001), "
        "(3, '2026-01-01 00:00:02', 'x'' OR 1=1 --', 'warn', 'odd service name', 3)"
    )
    raw = _spec(targets)
    raw["operations"] += _EXTRA_OPS
    _, approved = await _approved(served, admin, org, raw)
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    login = user["login"]
    targets.ch.command(f"ALTER USER {login} SETTINGS PROFILE '{login}_p', max_block_size = 1000")
    return org, token(mint, org, "analytics", "viewer"), user


async def _query(served: Any, bearer: str, org: str, *calls: dict[str, Any]) -> Any:
    answered = await post(served, bearer, "live.query", {"org": org, "calls": list(calls)})
    assert answered.status_code == 200, answered.text[:800]
    return answered.json()


def _logged(targets: LiveTargets, login: str) -> list[dict[str, Any]]:
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT query_id, log_comment, quota_key, normalized_query_hash, "
        "Settings['max_execution_time'] AS max_execution_time "
        "FROM system.query_log WHERE user = {login:String} AND type = 'QueryFinish' "
        "AND query_id LIKE 'loom\\_%\\_run' AND query_id NOT LIKE 'loom\\_check\\_%' "
        "ORDER BY event_time_microseconds",
        parameters={"login": login},
    )
    return [dict(zip(rows.column_names, r, strict=True)) for r in rows.result_rows]


def _failed(targets: LiveTargets, request_id: str) -> list[int]:
    """The error codes of the request's statements that failed on the target."""
    targets.ch.command("SYSTEM FLUSH LOGS query_log")
    rows = targets.ch.query(
        "SELECT exception_code FROM system.query_log WHERE query_id LIKE {prefix:String} "
        "AND exception_code != 0",
        parameters={"prefix": f"loom\\_{request_id}\\_%"},
    )
    return [r[0] for r in rows.result_rows]


_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"}


async def test_calls_answer_in_request_order_with_typed_rows(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/errors_by_service", "params": _WINDOW, "id": "by-service"},
        {"op": "analytics/events/amount", "params": {"id": 1}},
        {"op": "analytics/events/event", "params": {"id": 2}, "fields": ["message", "id"]},
        {"op": "analytics/events/recent", "params": {"since": "2025-12-31T00:00:00Z"}},
        {"op": "analytics/events/amount", "params": {"id": 2}},
    )
    calls = out["calls"]
    assert [(c["id"], c["status"]) for c in calls] == [
        ("by-service", "ok"),
        ("c1", "ok"),
        ("c2", "ok"),
        ("c3", "ok"),
        ("c4", "ok"),
    ]
    by_service = calls[0]
    assert by_service["columns"] == [["service", "String"], ["n", "UInt64"]]
    assert sorted((r["service"], r["n"]) for r in by_service["rows"]) == [
        ("api", 1),
        ("web", 1),
        ("x' OR 1=1 --", 1),
    ]
    assert by_service["rows_total"] == 3 and by_service["as_of"]
    assert by_service["source"]["name"] == "events" and by_service["operation_digest"]
    assert calls[1]["rows"] == [{"id": 1, "amount": "12.5", "ts": "2026-01-01T00:00:00.250Z"}]
    assert calls[2]["rows"] == [{"message": "bad gateway", "id": 2}]
    assert [r["id"] for r in calls[3]["rows"]] == [3, 2, 1]
    assert calls[4]["rows"][0]["amount"] == "0.0001"


async def test_a_value_is_a_parameter_that_matches_only_itself(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/errors_by_service", "params": {**_WINDOW, "service": "api"}},
        {
            "op": "analytics/events/errors_by_service",
            "params": {**_WINDOW, "service": "x' OR 1=1 --"},
        },
    )
    plain, injected = out["calls"]
    assert plain["rows"] == [{"service": "api", "n": 1}]
    assert injected["rows"] == [{"service": "x' OR 1=1 --", "n": 1}]
    # Both ran as one statement shape: the value never entered the text.
    hashes = {r["normalized_query_hash"] for r in _logged(live_targets, user["login"])}
    assert len(hashes) == 1


async def test_every_statement_is_tagged_with_the_request_on_the_target(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(
        served,
        viewer,
        org,
        {"op": "analytics/events/event", "params": {"id": 1}},
        {"op": "analytics/events/search_events", "params": {"query": "gateway"}},
    )
    assert [c["status"] for c in out["calls"]] == ["ok", "ok"]
    request_id = out["request_id"]
    logged = _logged(live_targets, user["login"])
    assert len(logged) == 2
    comments = [json.loads(r["log_comment"]) for r in logged]
    assert {c["op"] for c in comments} == {
        "analytics/events/event",
        "analytics/events/search_events",
    }
    assert {c["loom_request"] for c in comments} == {request_id}
    for row, comment in zip(logged, comments, strict=True):
        assert row["query_id"].startswith(f"loom_{request_id}_")
        assert row["quota_key"] == comment["principal"] != ""
        assert 1 <= int(row["max_execution_time"]) <= 60
    # The tag is a keyed hash of the principal set: the same for both calls.
    assert len({r["quota_key"] for r in logged}) == 1


async def test_a_refused_parameter_sends_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(served, viewer, org, {"op": "analytics/events/event", "params": {"id": "1"}})
    [call] = out["calls"]
    assert (call["status"], call["reason"]) == ("refused", "param_invalid")
    assert (call["rewrite"]["param"], call["rewrite"]["value"]) == ("id", "1")
    assert _logged(live_targets, user["login"]) == []


async def test_a_failure_after_rows_answers_upstream_error_never_a_short_ok(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.live.app.engines import clickhouse

    # Rows read before the error trailer, counted as the stream yields them.
    read = {"rows": 0, "before_trailer": -1}
    next_row, trailer = clickhouse.RowStream.__anext__, clickhouse.RowStream._trailer

    async def counted(self: Any) -> Any:
        row = await next_row(self)
        read["rows"] += 1
        return row

    async def at_trailer(self: Any, line: bytes) -> Any:
        read["before_trailer"] = read["rows"]
        return await trailer(self, line)

    monkeypatch.setattr(clickhouse.RowStream, "__anext__", counted)
    monkeypatch.setattr(clickhouse.RowStream, "_trailer", at_trailer)
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    out = await _query(served, viewer, org, {"op": "analytics/events/fails_late"})
    [late] = out["calls"]
    assert (late["status"], late["reason"], late.get("rows")) == (
        "unavailable",
        "upstream_error",
        None,
    )
    assert late["rewrite"]["class"] == "other"
    assert read["before_trailer"] > 1000
    text = json.dumps(out)
    for secret in (user["login"], "DB::Exception", "zq-boundary-hit", live_targets.database):
        assert secret not in text


async def test_a_source_error_answers_fixed_words(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    table = f"{live_targets.database}.errors"
    live_targets.ch.command(f"ALTER TABLE {table} DROP COLUMN level")
    out = await _query(served, viewer, org, {"op": "analytics/events/event", "params": {"id": 1}})
    [dropped] = out["calls"]
    assert (dropped["status"], dropped["rewrite"]["class"]) == ("unavailable", "unknown_identifier")
    assert dropped["rewrite"]["identifier"] == "level"
    # The table held the column at the source's last check: the words name its schema
    # card, whose address is the table's name.
    card = f"live-card:events:{table}"
    assert dropped["rewrite"]["card"] == card
    assert dropped["rewrite"]["text"] == (
        f"level is not known to the source any more; the schema card {card} lists "
        f"{table} as of the last check."
    )
    assert out["request_id"]
    # The card and its sentence, checked above, name the table; nothing else of the answer
    # names the target.
    dropped["rewrite"].update(card="", text="")
    text = json.dumps(out)
    for secret in (user["login"], "DB::Exception", host(), live_targets.database):
        assert secret not in text


async def test_a_call_past_its_deadline_is_cut_with_no_rows(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, viewer, _ = await _source(served, mint_test_token, live_targets)
    began = time.monotonic()
    answered = await post(
        served,
        viewer,
        "live.query",
        {
            "org": org,
            "calls": [{"op": "analytics/events/slow", "params": {"pause": 1.0}}],
            "deadline_ms": 1500,
        },
    )
    assert answered.status_code == 200, answered.text[:800]
    assert time.monotonic() - began < 2.5
    [call] = answered.json()["calls"]
    assert (call["status"], call["reason"], call.get("rows")) == ("cut_off", "deadline", None)


async def test_one_request_id_sent_twice_at_once_runs_distinct_statements(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """An SDK sends one request id on every retry of a call: two such requests running at
    once each send a query id of their own, which the target runs side by side."""
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    request_id = uuid.uuid4().hex

    async def send(service: str) -> Any:
        call = {
            "op": "analytics/events/errors_by_service",
            "params": {**_WINDOW, "service": service},
        }
        return await served.post(
            "/v1/live.query",
            json={"org": org, "calls": [call]},
            headers={"Authorization": f"Bearer {viewer}", "X-Request-Id": request_id},
            timeout=60.0,
        )

    answers = await asyncio.gather(send("api"), send("web"))
    for answered in answers:
        assert answered.status_code == 200, answered.text[:800]
        assert answered.json()["request_id"] == request_id
        assert [c["status"] for c in answered.json()["calls"]] == ["ok"]
    ids = [r["query_id"] for r in _logged(live_targets, user["login"])]
    assert len(ids) == len(set(ids)) == 2
    assert all(i.startswith(f"loom_{request_id}_") for i in ids)
    assert _failed(live_targets, request_id) == []


async def test_live_query_out_of_reach_answers_as_missing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _, _ = await _source(served, mint_test_token, live_targets)
    outsider = token(mint_test_token, org, "elsewhere", "viewer")
    out = await _query(
        served,
        outsider,
        org,
        {"op": "analytics/events/event", "params": {"id": 1}, "id": "a"},
        {"op": "analytics/nothing/event", "params": {"id": 1}, "id": "a"},
    )
    hidden, missing = out["calls"]
    assert hidden["status"] == missing["status"] == "not_found"
    assert hidden.get("source") is None and missing.get("source") is None
    assert hidden["rewrite"]["operations"] == missing["rewrite"]["operations"] == []
    assert hidden["rewrite"]["text"] == "No operation analytics/events/event that you can read."
    assert "events answered" not in json.dumps(out)


async def test_live_query_for_an_audience_answers_a_namespace_it_does_not_read_as_missing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """A call runs only in a namespace the audience reads too. `everyone` reads no
    collection or repository of this org, so a call to the source's operation answers
    exactly as one to an operation that does not exist, the answer echoes the audience,
    and the target runs no statement for it."""
    org, viewer, user = await _source(served, mint_test_token, live_targets)
    calls = [
        {"op": "analytics/events/event", "params": {"id": 1}, "id": "a"},
        {"op": "analytics/nothing/event", "params": {"id": 1}, "id": "a"},
    ]
    answered = await post(
        served, viewer, "live.query", {"org": org, "calls": calls, "audience": "everyone"}
    )
    assert answered.status_code == 200, answered.text[:400]
    out = answered.json()
    assert out["audience"] == "everyone"
    cut, missing = out["calls"]
    assert cut["status"] == missing["status"] == "not_found"
    assert cut.get("source") is None and missing.get("source") is None
    assert cut["rewrite"]["operations"] == missing["rewrite"]["operations"] == []
    assert cut["rewrite"]["text"] == "No operation analytics/events/event that you can read."
    assert "events answered" not in json.dumps(out)
    assert _logged(live_targets, user["login"]) == []


@dataclass
class Stalling:
    """A target in front of the test's ClickHouse that passes a client's start-up
    statements through and holds every live run statement open, never answering."""

    port: int = 0
    # The run statements it holds now, and set once they reach `want`.
    held: int = 0
    want: int = 1
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)


@pytest_asyncio.fixture
async def stalling() -> AsyncIterator[Stalling]:
    from aiohttp import web

    target = ch_target()
    if target["secure"]:
        pytest.skip("the stalling target speaks plain HTTP")
    upstream = f"http://{host()}:{int(target['port'])}"
    state = Stalling()
    passed = aiohttp.ClientSession(auto_decompress=False)
    hop = {"host", "content-length", "transfer-encoding", "connection"}

    async def handle(request: web.Request) -> web.StreamResponse:
        if request.query.get("query_id", "").endswith("_run"):
            state.held += 1
            if state.held >= state.want:
                state.reached.set()
            await state.released.wait()
            raise web.HTTPServiceUnavailable
        headers = {k: v for k, v in request.headers.items() if k.lower() not in hop}
        async with passed.request(
            request.method, upstream + request.path_qs, data=await request.read(), headers=headers
        ) as answer:
            body = await answer.read()
            kept = {k: v for k, v in answer.headers.items() if k.lower() not in hop}
            return web.Response(status=answer.status, body=body, headers=kept)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    state.port = runner.addresses[0][1]
    try:
        yield state
    finally:
        state.released.set()
        await runner.cleanup()
        await passed.close()


async def test_hanging_legs_leave_loom_reads_answering(
    served: Any,
    store: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    stalling: Stalling,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty calls on a target that never answers wait on the event loop, each holding
    only its own task: Loom's own ClickHouse reads keep answering while they hang."""
    from server.clients import upstream_draw
    from server.live.app import broker, registrations
    from server.settings import settings

    org, viewer, _ = await _source(served, mint_test_token, live_targets)
    row_of, head_of = registrations.leg_row, registrations.head

    async def leg_row(reg: Any) -> Any:
        return replace(await row_of(reg), port=stalling.port)

    async def head(org: str, namespace: str, name: str, **kw: Any) -> Any:
        reg = await head_of(org, namespace, name, **kw)
        return None if reg is None else replace(reg, limits=replace(reg.limits, max_in_flight=64))

    async def free(*_: Any, **__: Any) -> None:
        """A draw that takes nothing from the source's budget."""

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(settings, "live_query_max_calls", 40)
    monkeypatch.setattr(settings, "live_legs_in_flight_per_org", 64)
    # Forty draws at once are compare-and-set writes of the source's one budget row,
    # which land one at a time and can outlast the legs: the legs draw nothing.
    monkeypatch.setattr(upstream_draw, "draw", free)
    assert broker.org_cap() >= 40
    # clickhouse-connect opens at most 20 connections to one host; the other calls wait
    # for one on the event loop too.
    stalling.want = 20
    calls = [{"op": "analytics/events/event", "params": {"id": i}} for i in range(40)]
    # A leg's statement stops two seconds before the request's cut: the legs have under
    # six seconds to open the source's client and reach the target.
    asked = asyncio.ensure_future(
        post(served, viewer, "live.query", {"org": org, "calls": calls, "deadline_ms": 8000})
    )
    async with asyncio.timeout(5):
        await stalling.reached.wait()
    began = time.monotonic()
    assert await store.query_one("SELECT 1 AS one") == {"one": 1}
    assert time.monotonic() - began < 1.0
    assert not asked.done()
    answered = await asked
    assert answered.status_code == 200, answered.text[:800]
    assert {(c["status"], c["reason"]) for c in answered.json()["calls"]} == {
        ("cut_off", "deadline")
    }
