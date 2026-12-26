"""A memory whose value is a JSON object is served with its strings as they were written.

The JSON column that holds the object beside its text types every path, and with date
inference on it keeps a string that reads as a date or a time as a Date or a DateTime and
renders it in another spelling. Each case here fails when a read serves that rendering:
when the client sends its statements with date inference on, when a read takes the object
from the column of a row stored that way, when a version written without a new value takes
its text from the column, or when `memory.aggregate` reads a string field from the column's
path. One row is served in that spelling: the one whose text a build that serves the column
wrote from it, until `memory.set` stores its value again.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

AGENT = "writer"
# Strings ClickHouse reads as a date or a time, in spellings it would not render, and one
# it reads as neither.
WRITTEN: dict[str, Any] = {
    "day": "2024-1-1",
    "no_such_day": "2025-02-30",
    "padded": " 2024-01-01 ",
    "instant": "2024-01-01T10:00:00Z",
    "slashes": "2024/01/01",
    "fraction": "2024-01-01 10:00:00.5",
    "plain": "a plain string",
    "nested": {"since": "2024-1-1 1:2:3"},
    "days": ["2024-1-1", "2024-2-2"],
}
REVISED: dict[str, Any] = {"day": "2023-3-3", "until": "2023-02-29", "plain": "revised"}
AMENDED: dict[str, Any] = {"day": "2022-2-2", "plain": "amended"}


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    me = minted_identity(mint_test_token, "as-written")
    # namespace.snapshot takes an admin.
    token = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin", "writer"])
    return {**me, "token": token}


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


async def _post(
    client: httpx.AsyncClient, me: dict[str, str], op: str, **body: Any
) -> httpx.Response:
    sent = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **body}
    return await past_rate_limit(lambda: client.post(f"/v1/{op}", json=sent))


async def _ok(
    client: httpx.AsyncClient, me: dict[str, str], op: str, **body: Any
) -> dict[str, Any]:
    r = await _post(client, me, op, **body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _objects(answer: Any) -> list[dict[str, Any]]:
    """Every object under `answer` that holds the field `plain`: the value an op serves,
    wherever its answer carries it."""
    if isinstance(answer, dict):
        own = [answer] if "plain" in answer else []
        return own + [o for v in answer.values() for o in _objects(v)]
    if isinstance(answer, list):
        return [o for v in answer for o in _objects(v)]
    return []


def _texts(answer: Any) -> list[str]:
    """Every string under `answer`: where an op prints the value as text."""
    if isinstance(answer, dict):
        return [t for v in answer.values() for t in _texts(v)]
    if isinstance(answer, list):
        return [t for v in answer for t in _texts(v)]
    return [answer] if isinstance(answer, str) else []


async def _served(
    client: httpx.AsyncClient, me: dict[str, str], key: str, memory_id: str
) -> dict[str, list[dict[str, Any]]]:
    """The objects each read op that answers a parsed value serves for `key`."""
    reads: dict[str, dict[str, Any]] = {
        "memory.get": {"memory_key": key},
        "memory.get_by_id": {"memory_id": memory_id},
        "memory.bulk_get": {"memory_keys": [key]},
        "memory.list": {},
        "memory.history": {"memory_key": key},
    }
    return {op: _objects(await _ok(client, me, op, **body)) for op, body in reads.items()}


async def test_every_read_serves_an_object_with_its_strings_as_written(
    client: httpx.AsyncClient, me: dict[str, str]
) -> None:
    """Fails when a read serves a string of an object in another spelling than the one
    written, or a hash that is not the one the write answered."""
    written = await _ok(
        client, me, "memory.set", memory_key="period", value=WRITTEN, wait_for_verdict=True
    )
    served = await _served(client, me, "period", written["memory_id"])
    assert served == {op: [WRITTEN] for op in served}

    # The ops that print the value as text print the text that was written.
    text = json.dumps(WRITTEN)
    for op, body in (
        ("memory.search", {"query": "a plain string 2024-1-1"}),
        ("context.pack", {"query": "a plain string"}),
        ("namespace.snapshot", {}),
    ):
        answer = await _ok(client, me, op, **body)
        assert any(text in t for t in _texts(answer)), f"{op}: {json.dumps(answer)[:600]}"

    # One hash for the row: the write's, the read's, and the one a precondition takes.
    got = await _ok(client, me, "memory.get", memory_key="period")
    assert got["content_sha256"] == written["content_sha256"]
    stale = await _post(
        client, me, "memory.set", memory_key="period", value=REVISED, if_match_sha256="0" * 64
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["current_sha256"] == written["content_sha256"]
    await _ok(
        client,
        me,
        "memory.set",
        memory_key="period",
        value=REVISED,
        if_match_sha256=written["content_sha256"],
    )
    assert (await _ok(client, me, "memory.get", memory_key="period"))["value"] == REVISED


async def test_an_update_and_an_amendment_are_served_as_written(
    client: httpx.AsyncClient, me: dict[str, str]
) -> None:
    """Fails when the text `memory.update` or `memory.amend` stores is served in another
    spelling: by the head, by the history, or by a read about the amended period."""
    first = await _ok(client, me, "memory.set", memory_key="period", value=WRITTEN)
    updated = await _ok(
        client,
        me,
        "memory.update",
        memory_key="period",
        value=REVISED,
        if_match_sha256=first["content_sha256"],
    )
    head = await _ok(client, me, "memory.get", memory_key="period")
    assert (head["value"], head["content_sha256"]) == (REVISED, updated["content_sha256"])
    history = _objects(await _ok(client, me, "memory.history", memory_key="period"))
    assert REVISED in history and WRITTEN in history, history

    now = datetime.now(UTC)
    span = {
        "valid_from": (now - timedelta(days=20)).isoformat(),
        "valid_to": (now - timedelta(days=10)).isoformat(),
    }
    amended = await _ok(client, me, "memory.amend", memory_key="period", value=AMENDED, **span)
    assert amended["amended"], amended
    about = (now - timedelta(days=15)).isoformat()
    past = await _ok(client, me, "memory.get", memory_key="period", as_of=about)
    assert (past["verdict"], past["value"]) == ("value", AMENDED)
    assert (await _ok(client, me, "memory.get", memory_key="period"))["value"] == REVISED


async def test_a_value_field_is_grouped_and_filtered_by_its_text_as_written(
    client: httpx.AsyncClient, me: dict[str, str]
) -> None:
    """Fails when `memory.aggregate` groups by, or filters on, the spelling ClickHouse
    renders a date in rather than the string the row holds."""
    await _ok(client, me, "memory.set", memory_key="jan", value={"day": "2024-1-1", "n": 2})
    await _ok(client, me, "memory.set", memory_key="jan-padded", value={"day": "2024-01-01"})

    # memory.aggregate reads ClickHouse alone: under the Postgres authority it counts a
    # write once that write is published there.
    async def both_counted() -> bool:
        total = await _ok(client, me, "memory.aggregate", agg_func="count")
        return [r["metric"] for r in total["rows"]] == [2.0]

    await eventually(both_counted, description="memory.aggregate to count both keys")
    grouped = await _ok(client, me, "memory.aggregate", agg_func="count", group_by=["day"])
    assert sorted((r["group"]["day"], r["metric"]) for r in grouped["rows"]) == [
        ("2024-01-01", 1.0),
        ("2024-1-1", 1.0),
    ]
    for day, keys in (("2024-1-1", 1.0), ("2024-01-01", 1.0), ("2024-01-1", 0.0)):
        out = await _ok(client, me, "memory.aggregate", agg_func="count", filter={"day": day})
        assert [r["metric"] for r in out["rows"]] == [keys], (day, out)
    # A field that is a number in the text is still read: the string read answers none.
    by_number = await _ok(client, me, "memory.aggregate", agg_func="count", group_by=["n"])
    assert sorted(r["group"]["n"] for r in by_number["rows"]) == ["", "2"]


def _stored_types(ch: Any, me: dict[str, str], key: str) -> tuple[str, str]:
    """The newest stored row of `key`: its JSON column's path types and its rendering."""
    rows = ch.query(
        "SELECT toString(JSONAllPathsWithTypes(value_json)), toString(value_json) "
        "FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key = {key:String} ORDER BY version DESC LIMIT 1",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
    ).result_rows
    return str(rows[0][0]), str(rows[0][1])


def _store_with_inference(ch: Any, me: dict[str, str], key: str) -> None:
    """Write the head of `key` again as its next version, its JSON column parsed from its
    text with date inference on: the row a build that leaves inference on stores."""
    ch.command(
        "INSERT INTO loom.memory "
        "SELECT * REPLACE (CAST(value AS JSON) AS value_json, version + 1 AS version) "
        "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key = {key:String}",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
        settings={"input_format_try_infer_dates": 1, "input_format_try_infer_datetimes": 1},
    )


async def test_a_row_stored_with_date_inference_on_is_served_as_written(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any, control_plane_url: str
) -> None:
    """Fails when a write stores a date-like string as a Date, or when a read takes the
    object of a row stored that way from its JSON column instead of its text."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
    if authority == "postgres":
        pytest.skip("the JSON column serves no read under the Postgres authority")
    written = await _ok(client, me, "memory.set", memory_key="period", value=WRITTEN)
    types, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "period")
    assert "Date" not in types, f"the write stored a string as a date: {types}"
    assert json.loads(rendered) == WRITTEN

    await asyncio.to_thread(_store_with_inference, ch_client, me, "period")
    types, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "period")
    assert "Date" in types and json.loads(rendered) != WRITTEN, (types, rendered)

    served = await _served(client, me, "period", written["memory_id"])
    history = served.pop("memory.history")
    assert served == {op: [WRITTEN] for op in served}
    assert history and all(version == WRITTEN for version in history), history
    got = await _ok(client, me, "memory.get", memory_key="period")
    assert got["content_sha256"] == written["content_sha256"]
    grouped = await _ok(client, me, "memory.aggregate", agg_func="count", group_by=["day"])
    assert [r["group"]["day"] for r in grouped["rows"]] == ["2024-1-1"]
    one = await _ok(client, me, "memory.aggregate", agg_func="count", filter={"day": "2024-1-1"})
    assert [r["metric"] for r in one["rows"]] == [1.0]


def _stored_text(ch: Any, me: dict[str, str], key: str) -> str:
    """The text the newest stored row of `key` holds."""
    rows = ch.query(
        "SELECT value FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key = {key:String} ORDER BY version DESC LIMIT 1",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
    ).result_rows
    return str(rows[0][0])


def _carry_the_rendering(ch: Any, me: dict[str, str], key: str, rendered: str) -> None:
    """Write the head of `key` again as its next version with `rendered`, its JSON
    column's rendering, as its text: the version a build that serves an object from the
    column writes without a new value."""
    ch.command(
        "INSERT INTO loom.memory SELECT * REPLACE ({text:String} AS value, "
        "CAST({text:String} AS JSON) AS value_json, version + 1 AS version) "
        "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key = {key:String}",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key, "text": rendered},
        settings={"input_format_try_infer_dates": 1, "input_format_try_infer_datetimes": 1},
    )


async def test_a_version_written_without_a_new_value_keeps_the_strings_as_written(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any, control_plane_url: str
) -> None:
    """Fails when a version written without a new value (a lock) over a row stored with
    date inference on takes its text from the row's JSON column: the read, the history
    and the hash would then serve ClickHouse's spelling."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
    if authority == "postgres":
        pytest.skip("the JSON column serves no read under the Postgres authority")
    written = await _ok(client, me, "memory.set", memory_key="period", value=WRITTEN)
    await asyncio.to_thread(_store_with_inference, ch_client, me, "period")
    locked = await _ok(
        client, me, "memory.lock", memory_key="period", mode="no_delete", reason="kept"
    )
    assert locked["locked"], locked

    got = await _ok(client, me, "memory.get", memory_key="period")
    assert (got["value"], got["content_sha256"]) == (WRITTEN, written["content_sha256"])
    history = _objects(await _ok(client, me, "memory.history", memory_key="period"))
    assert history and all(version == WRITTEN for version in history), history
    # The lock's own row: its text holds the strings as written, and its column the
    # rendering of the row it copies.
    assert json.loads(await asyncio.to_thread(_stored_text, ch_client, me, "period")) == WRITTEN
    types, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "period")
    assert "Date" not in types and json.loads(rendered) != WRITTEN, (types, rendered)


async def test_a_row_whose_text_holds_the_other_spelling_is_served_so_until_it_is_set_again(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any, control_plane_url: str
) -> None:
    """Fails when `memory.set` over a row whose text holds ClickHouse's spelling (a build
    that serves an object from the column copied it there) does not store the value as
    written again, or when the read of such a row fails."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
    if authority == "postgres":
        pytest.skip("the JSON column serves no read under the Postgres authority")
    written = await _ok(client, me, "memory.set", memory_key="period", value=WRITTEN)
    await asyncio.to_thread(_store_with_inference, ch_client, me, "period")
    _, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "period")
    await asyncio.to_thread(_carry_the_rendering, ch_client, me, "period", rendered)

    # The written text is in no column of the row: the read serves the text it holds.
    got = await _ok(client, me, "memory.get", memory_key="period")
    assert got["value"] == json.loads(rendered) != WRITTEN
    again = await _ok(
        client,
        me,
        "memory.set",
        memory_key="period",
        value=WRITTEN,
        if_match_sha256=got["content_sha256"],
    )
    assert again["content_sha256"] == written["content_sha256"]
    got = await _ok(client, me, "memory.get", memory_key="period")
    assert (got["value"], got["content_sha256"]) == (WRITTEN, written["content_sha256"])
    types, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "period")
    assert "Date" not in types and json.loads(rendered) == WRITTEN, (types, rendered)


# Objects whose keys, read as paths, give one path two values, which the JSON column refuses,
# or a value and members, of which the text it renders loses the value.
REPEATED: dict[str, dict[str, Any]] = {
    "two-values": {"plain": "a tide", "tide.high": 1.0, "tide": {"high": 2, "low": None}, "n": 2},
    "value-and-members": {"plain": "a tide", "tide": "spring", "tide.high": 2, "n": 2},
}


@pytest.mark.parametrize("shape", list(REPEATED))
async def test_an_object_that_gives_one_path_two_values_is_stored_as_written(
    client: httpx.AsyncClient, me: dict[str, str], shape: str
) -> None:
    """Fails when such an object reaches the JSON column: the insert is refused, the call
    answers 500, and the key's fences hold its next write until they expire; or the read
    serves the column's text, a value short."""
    value = REPEATED[shape]
    first = await _ok(
        client, me, "memory.set", memory_key="tide", value=value, wait_for_verdict=True
    )
    served = await _served(client, me, "tide", first["memory_id"])
    assert served == {op: [value] for op in served}
    text = json.dumps(value)
    for op, body in (("memory.search", {"query": "a tide"}), ("namespace.snapshot", {})):
        answer = await _ok(client, me, op, **body)
        assert any(text in t for t in _texts(answer)), f"{op}: {json.dumps(answer)[:600]}"

    # The other writers of a value, and a version written without a new one.
    revised = {**value, "plain": "a neap tide"}
    updated = await _ok(client, me, "memory.update", memory_key="tide", value=revised)
    await _ok(client, me, "memory.lock", memory_key="tide", reason="kept")
    got = await _ok(client, me, "memory.get", memory_key="tide")
    assert (got["value"], got["content_sha256"]) == (revised, updated["content_sha256"])
    entry = {"memory_key": "bulk-tide", "value": {**value, "plain": "a spring tide"}}
    await _ok(client, me, "memory.bulk_set", entries=[entry])
    got = await _ok(client, me, "memory.get", memory_key="bulk-tide")
    assert got["value"] == entry["value"]

    # A number of such a row is read from its text too.
    counted = await _ok(client, me, "memory.aggregate", agg_func="count", group_by=["n"])
    assert [(r["group"], r["metric"]) for r in counted["rows"]] == [({"n": "2"}, 2.0)]
    summed = await _ok(
        client, me, "memory.aggregate", agg_func="sum", agg_field="n", filter={"n": "2"}
    )
    assert [r["metric"] for r in summed["rows"]] == [4.0]

    # A period's correction, and a restore of the namespace's snapshot.
    now = datetime.now(UTC)
    period = {"valid_from": now - timedelta(days=3), "valid_to": now - timedelta(days=2)}
    amended = {**value, "plain": "a low tide"}
    await _ok(
        client,
        me,
        "memory.amend",
        memory_key="bulk-tide",
        value=amended,
        **{at: when.isoformat() for at, when in period.items()},
    )
    history = await _ok(client, me, "memory.history", memory_key="bulk-tide")
    assert amended in _objects(history)
    snapshot = await _ok(client, me, "namespace.snapshot")
    target = f"{me['namespace']}-back"
    restored = await _ok(client, me, "namespace.restore", target_namespace=target, payload=snapshot)
    assert restored["restored"]
    got = await _ok(client, {**me, "namespace": target}, "memory.get", memory_key="tide")
    assert got["value"] == revised


async def test_what_the_json_column_drops_is_served_as_before(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any, control_plane_url: str
) -> None:
    """Fails when the read of an object's text changes more than its strings: a row with
    no date-like string is served as its JSON column renders it (no null member, no empty
    object, a whole float as an integer), so its hash is the one every build serves."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
    if authority == "postgres":
        pytest.skip("the JSON column serves no read under the Postgres authority")
    value = {"plain": "x", "none": None, "empty": {}, "whole": 1.0, "items": [1, None, "a"]}
    await _ok(client, me, "memory.set", memory_key="shape", value=value)
    _, rendered = await asyncio.to_thread(_stored_types, ch_client, me, "shape")
    got = await _ok(client, me, "memory.get", memory_key="shape")
    assert json.dumps(got["value"], sort_keys=True) == json.dumps(
        json.loads(rendered), sort_keys=True
    )


# Objects the JSON column does not render as written: it renders a whole float as an
# integer and keeps no null member and no empty object. The column of the last two is
# `{}`, as for a value that is no object.
NOT_AS_WRITTEN: dict[str, dict[str, Any]] = {
    "whole-float": {"score": 1.0},
    "null-member": {"note": None, "topic": "tide tables"},
    "empty-object": {"meta": {}, "topic": "tide tables"},
    "sole-null-member": {"note": None},
    "sole-empty-object": {"meta": {}},
}


async def _the_clickhouse_authority(control_plane_url: str) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
    if authority == "postgres":
        pytest.skip("the embeddings insert reads no JSON column under the Postgres authority")


def _live_vectors(ch: Any, me: dict[str, str], key: str) -> list[tuple[int, str]]:
    """The live embedding rows of `key`: the width of each one's vector and its excerpt."""
    rows = ch.query(
        "SELECT embedding_dim, content_excerpt FROM loom.memory_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String} "
        "AND tombstoned_at IS NULL",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
    ).result_rows
    return [(int(r[0]), str(r[1])) for r in rows]


async def _found_by_its_text(
    client: httpx.AsyncClient, me: dict[str, str], ch: Any, key: str, value: dict[str, Any]
) -> None:
    """`key` holds one live embedding row, a vector of the text `value` was sent as, and
    `memory.search` returns the key with that text."""
    text = json.dumps(value)
    vectors = await asyncio.to_thread(_live_vectors, ch, me, key)
    assert [(dim > 0, text in excerpt) for dim, excerpt in vectors] == [(True, True)], vectors
    found = await _ok(client, me, "memory.search", query=text)
    hits = [h["content_excerpt"] for h in found["results"] if h["memory_key"] == key]
    assert hits and all(text in hit for hit in hits), found["results"]


@pytest.mark.parametrize("value", list(NOT_AS_WRITTEN.values()), ids=list(NOT_AS_WRITTEN))
async def test_an_object_the_column_does_not_render_as_written_is_embedded(
    client: httpx.AsyncClient,
    me: dict[str, str],
    ch_client: Any,
    control_plane_url: str,
    value: dict[str, Any],
) -> None:
    """Fails when the embeddings insert admits a row only under the hash of the object as
    a read serves it: a write stores the hash of the value sent, so the row of an object
    with a whole float, or with a null member or an empty object beside another member,
    is dropped and `memory.search` never returns the memory."""
    await _the_clickhouse_authority(control_plane_url)
    await _ok(client, me, "memory.set", memory_key="shape", value=value, wait_for_verdict=True)
    await _found_by_its_text(client, me, ch_client, "shape", value)


@pytest.mark.parametrize("shape", ["whole-float", "null-member", "empty-object"])
async def test_such_an_object_replaces_the_search_row_of_the_value_before_it(
    client: httpx.AsyncClient,
    me: dict[str, str],
    ch_client: Any,
    control_plane_url: str,
    shape: str,
) -> None:
    """Fails when the row of the new value is dropped: nothing then retires the row of
    the value it replaced, and `memory.search` finds the key by that value's text."""
    await _the_clickhouse_authority(control_plane_url)
    before = {"topic": "harbour pilots"}
    await _ok(client, me, "memory.set", memory_key="shape", value=before, wait_for_verdict=True)
    await _found_by_its_text(client, me, ch_client, "shape", before)
    await _ok(client, me, "memory.set", memory_key="shape", value=NOT_AS_WRITTEN[shape])
    await _found_by_its_text(client, me, ch_client, "shape", NOT_AS_WRITTEN[shape])
