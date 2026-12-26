"""The parity replay's checks against a fake server: check rows read or are refused by line,
the fixture's answers are answers the server gives, each signal's figures match the
hand-computed report, `known_as_of` goes only where the op answers it for that time, the
documented check runs, each check reads under its label's read-only token, a cut graph is
read on through its `cut.next` and any other cut figure is incomplete and never equal, a
refused read or a live call that answered no rows is an error row, a field not applied or
a rerank stops the run, the report is deterministic and names nobody, and the command and
the harness agree."""

from __future__ import annotations

import argparse
import asyncio
import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom.capabilities import Capabilities
from loom.parity import replay, report, signals
from loom.parity.recording import RecordingError, read_id_map, read_recording

from bench import baseline_replay
from server.operations.capabilities import capability_snapshot
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.parity_fake import FIXTURES, TOKENS, ParityServer

BASE = "http://loom.example.test"
DOCS = Path(__file__).parents[2] / "docs" / "benchmarks" / "running.md"
MAPPED = (
    "--principal-token",
    "bot=env:BOT_TOKEN",
    "--principal-token",
    "person=env:PERSON_TOKEN",
    "--principal-token",
    "reference=env:REF_TOKEN",
)
RECORDED = "2026-11-02T10:00:00.000Z"
CHECK_PATHS = {f"/v1/{op}" for op in signals.CHECK_OPS}
# The exposure check's query, which no recorded query holds.
EXPOSURE_QUERY = "release checklist"
# What the fixture's answers hold that the report must not: person names, facet values,
# named-read cells and the exposure check's query and passages.
PERSONS = ("Ada.Lovelace", "ada.lovelace", "grace.hopper", "linus.t", "margaret.h", "alan.t")
FACET_VALUES = ("shipped", "in_review", "triage", "blocked")
CELLS = ("zone-a", "zone-b", "zone-c", "zone-d")
TEXT = (EXPOSURE_QUERY, "Release checklist")


@pytest.fixture
def srv(monkeypatch: pytest.MonkeyPatch) -> ParityServer:
    for var, token in TOKENS.items():
        monkeypatch.setenv(var, token)
    return ParityServer().install(monkeypatch)


def lines() -> list[dict[str, Any]]:
    text = (FIXTURES / "recording.jsonl").read_text().splitlines()
    return [json.loads(line) for line in text]


def check_line(check_id: str) -> dict[str, Any]:
    return next(x for x in lines() if x.get("id") == check_id)


def parse(tmp_path: Path, *extra: str, recording: Path | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    replay.add_arguments(ap)
    return ap.parse_args(
        [
            "--recording",
            str(recording or FIXTURES / "recording.jsonl"),
            "--map",
            str(FIXTURES / "idmap.csv"),
            "--k",
            "3",
            "--out",
            str(tmp_path / "out"),
            *extra,
        ]
    )


async def run(
    tmp_path: Path, *extra: str, recording: Path | None = None, default_token: str | None = None
) -> int:
    args = parse(tmp_path, *MAPPED, *extra, recording=recording)
    return await replay.run(args, base_url=BASE, default_token=default_token)


def written(tmp_path: Path) -> tuple[str, str]:
    out = tmp_path / "out"
    return (out / "parity-report.json").read_text(), (out / "parity-report.md").read_text()


def rows(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """The report's signal rows by check id."""
    d = json.loads(written(tmp_path)[0])
    return {r["check_id"]: r for r in d["signals"]["rows"]}


def is_check(path: str, body: dict[str, Any]) -> bool:
    """Whether a request is a check's: phases 1 and 2 also send `knowledge.get`, which asks
    no links, and `knowledge.search`, which sends a recorded query."""
    if path == "/v1/knowledge.get":
        return "links" in body
    if path == "/v1/knowledge.search":
        return body["query"] == EXPOSURE_QUERY
    return path in CHECK_PATHS


def check_requests(srv: ParityServer) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    return [(path, body, headers) for path, body, headers in srv.requests if is_check(path, body)]


def a_check(**fields: Any) -> dict[str, Any]:
    line = check_line("links-1")
    line.update(fields)
    return {k: v for k, v in line.items() if v is not None}


def links_figure(**fields: Any) -> dict[str, Any]:
    return {**check_line("links-1")["figure"], **fields}


def links_request(**arguments: Any) -> dict[str, Any]:
    request = check_line("links-1")["request"]
    return {"op": request["op"], "arguments": {**request["arguments"], **arguments}}


def write(tmp_path: Path, *rows: dict[str, Any]) -> Path:
    path = tmp_path / "recording.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.mark.parametrize(
    ("fields", "names"),
    [
        ({"signal": "rumours"}, "signal 'rumours' is not one of links, facets"),
        (
            {"request": {"op": "memory.set", "arguments": {"key": "k", "value": "v"}}},
            "memory.set is not a read the replay runs (one of: entity.history, knowledge.get",
        ),
        (
            {"request": {"op": "knowledge.list", "arguments": {}}},
            "knowledge.list is not a read the replay runs",
        ),
        # It takes no `rerank`, so its legs would rerank by the deployment's default.
        (
            {"request": {"op": "search.query", "arguments": {"query": "q"}}},
            "search.query is not a read the replay runs",
        ),
        ({"request": links_request(org="acme")}, "arguments hold org: the token's org is used"),
        ({"request": links_request(known_as_of=RECORDED)}, "the replay sets known_as_of"),
        ({"request": links_request(revision=2)}, "arguments hold revision: the replay sets"),
        (
            {"request": {"op": "knowledge.search", "arguments": {"query": "q", "rewrite": "on"}}},
            "arguments hold rewrite: it asks for a model call",
        ),
        ({"request": links_request(content="text")}, "content is not a request field of"),
        ({"figure": links_figure(pointer="graph/edges")}, "figure.pointer is not an RFC 6901"),
        ({"figure": links_figure(pointer="/graph/~2")}, "figure.pointer is not an RFC 6901"),
        ({"figure": links_figure(baseline=[3])}, "figure.baseline of links must be an object"),
        ({"figure": links_figure(baseline={"blocks": -1})}, "must be an object of counts"),
        ({"figure": links_figure(key="")}, "figure.key must name a field"),
        ({"figure": links_figure(key="edge.relation")}, "or be an RFC 6901 pointer"),
        (
            {"request": links_request(source_uri="doc:" + "x" * signals.CHECK_ARGS_MAX_CHARS)},
            f"characters; at most {signals.CHECK_ARGS_MAX_CHARS}",
        ),
        ({"principal": "default"}, "principal 'default' is a label the tokens keep"),
        ({"recorded_at": "2026-11-02T10:00:00"}, "recorded_at must be an ISO 8601 time"),
        ({"id": None}, "id is missing or malformed"),
    ],
)
def test_check_rows_parse_and_refuse(tmp_path: Path, fields: dict[str, Any], names: str) -> None:
    recording = read_recording(FIXTURES / "recording.jsonl")
    assert len(recording.queries) == 24
    assert [c.check_id for c in recording.checks] == [
        "links-1",
        "facets-1",
        "persons-1",
        "exposure-1",
        "named-read-1",
        "named-read-2",
    ]
    assert {c.signal for c in recording.checks} == set(signals.SIGNALS)
    for c in recording.checks:
        # Each fixture check is a request its op takes, once the token's org is added.
        OPERATIONS_BY_NAME[c.op].input_model.model_validate({**c.arguments, "org": "acme"})
    query = lines()[0]
    with pytest.raises(RecordingError) as e:
        read_recording(write(tmp_path, query, a_check(**fields)))
    assert str(e.value).startswith("recording.jsonl:2: ")
    assert names in str(e.value)


def test_the_fixture_answers_are_answers_the_server_gives() -> None:
    """Each scripted check answer validates as its op's answer, and the fake
    `ops.capabilities` lists every check op with request fields the op takes, `known_as_of`
    exactly where the op takes it."""
    answers = json.loads((FIXTURES / "answers.json").read_text())
    for by_op in answers["checks"].values():
        for op, entries in by_op.items():
            for entry in entries:
                OPERATIONS_BY_NAME[op].output_model.model_validate(entry["answer"])
    served = capability_snapshot()["ops"]
    listed = answers["capabilities"]["ops"]
    assert {entry["name"] for entry in listed} == signals.CHECK_OPS
    for entry in listed:
        fields = set(served[entry["name"]]["request_fields"])
        assert set(entry["request_fields"]) <= fields, entry["name"]
        assert ("known_as_of" in entry["request_fields"]) == ("known_as_of" in fields)


def test_a_repeated_check_id_names_both_lines(tmp_path: Path) -> None:
    with pytest.raises(RecordingError) as e:
        read_recording(write(tmp_path, a_check(), lines()[0], a_check()))
    assert str(e.value) == "recording.jsonl:3: check id 'links-1' is also on line 1"


async def test_each_signal_matches_hand_computed_figures(srv: ParityServer, tmp_path: Path) -> None:
    assert await run(tmp_path) == 1
    d = json.loads(written(tmp_path)[0])
    expected = json.loads((FIXTURES / "expected_report.json").read_text())
    assert d["signals"] == expected["signals"]
    got = rows(tmp_path)
    assert {r["state"] for r in got.values()} == {"compared"}
    links = got["links-1"]["figures"]
    assert (links["relations"], links["relations_equal"]) == (4, 1)
    assert {r: v["delta"] for r, v in links["by_relation"].items()} == {
        "blocks": 0,
        "cites": -1,
        "duplicates": 1,
        "relates_to": -1,
    }
    assert got["facets-1"]["figures"] == {
        "agreement": 0.8,
        "values_only_loom": 1,
        "values_only_baseline": 1,
    }
    assert got["persons-1"]["figures"] == {
        "matched": 2,
        "loom_only": 1,
        "baseline_only": 2,
        "precision": 0.6667,
        "recall": 0.5,
    }
    assert got["exposure-1"]["figures"] == {"loom": 5, "baseline": 6, "delta": -1, "ratio": 0.8333}
    same, differs = got["named-read-1"]["figures"], got["named-read-2"]["figures"]
    assert same["equivalent"] is True and same["digest_loom"] == same["digest_baseline"]
    assert differs["equivalent"] is False
    assert (differs["loom_only_rows"], differs["baseline_only_rows"]) == (1, 1)
    assert d["signals"]["summary"]["named_read"] == {
        "checks": 2,
        "compared": 2,
        "incomplete": 0,
        "errors": 0,
        "equivalent": 1,
    }


@pytest.mark.parametrize(
    ("extra", "when"),
    [((), RECORDED), (("--as-of", "2026-11-05T00:00:00Z"), "2026-11-05T00:00:00.000Z")],
)
async def test_checks_carry_known_as_of_where_the_read_answers_for_it(
    srv: ParityServer, tmp_path: Path, extra: tuple[str, ...], when: str
) -> None:
    await run(tmp_path, *extra)
    sent = {path: body for path, body, _ in check_requests(srv) if path != "/v1/live.query"}
    # The links of an item are read as they stand now, whatever time the op takes.
    assert "known_as_of" not in sent["/v1/knowledge.get"]
    assert sent["/v1/knowledge.search"]["known_as_of"] == when
    # The one check op that takes `rerank` is sent none: no deployment default reranks.
    assert sent["/v1/knowledge.search"]["rerank"] == "none"
    for path in ("/v1/knowledge.query", "/v1/entity.history"):
        assert "known_as_of" not in sent[path] and "rerank" not in sent[path]
    live = [body for path, body, _ in check_requests(srv) if path == "/v1/live.query"]
    assert len(live) == 2 and not [b for b in live if "known_as_of" in b]
    as_of = {check_id: r["as_of"] for check_id, r in rows(tmp_path).items()}
    assert as_of == {
        "links-1": "live",
        "exposure-1": when,
        "facets-1": "live",
        "persons-1": "live",
        "named-read-1": "live",
        "named-read-2": "live",
    }
    assert srv.paths().count("/v1/ops.capabilities") == 1


async def test_an_op_the_server_lists_without_known_as_of_reads_live(
    srv: ParityServer, tmp_path: Path
) -> None:
    for op in srv.answers["capabilities"]["ops"]:
        op["request_fields"] = [f for f in op["request_fields"] if f != "known_as_of"]
    await run(tmp_path)
    assert not [b for _, b, _ in check_requests(srv) if "known_as_of" in b]
    assert {r["as_of"] for r in rows(tmp_path).values()} == {"live"}


async def test_the_ops_catalogue_is_read_to_its_end(srv: ParityServer, tmp_path: Path) -> None:
    """A catalogue cut to its reply budget names the rest in `next_cursor`: the replay reads
    on, so an op listed on a later page is still sent `known_as_of`."""
    catalogue = srv.answers["capabilities"]
    listed = catalogue["ops"]
    assert [op["name"] for op in listed[3:]] == ["knowledge.search", "live.query"]
    first = {**catalogue, "ops": listed[:3], "next_cursor": "knowledge.query"}
    rest = {**catalogue, "ops": listed[3:]}

    def paged(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path != "/v1/ops.capabilities":
            return None
        return httpx.Response(200, json=rest if body.get("cursor") else first)

    srv.override = paged
    await run(tmp_path)
    sent = [body for path, body, _ in srv.requests if path == "/v1/ops.capabilities"]
    assert [body.get("cursor") for body in sent] == [None, "knowledge.query"]
    assert rows(tmp_path)["exposure-1"]["as_of"] == RECORDED


def exposure(op: str, arguments: dict[str, Any], pointer: str) -> signals.RecordedCheck:
    return signals.parse_check(
        {
            "kind": "check",
            "id": "exposure-9",
            "signal": "exposure",
            "recorded_at": RECORDED,
            "request": {"op": op, "arguments": arguments},
            "figure": {"pointer": pointer, "baseline": 1},
        }
    )


ITEM = {"namespace": "docs", "source_uri": "doc:runbook-7"}
SEARCH = {"namespace": "docs", "query": EXPOSURE_QUERY}


@pytest.mark.parametrize(
    ("op", "arguments", "pointer", "timed"),
    [
        ("knowledge.get", {**ITEM, "links": {}}, "/graph/edges", False),
        ("knowledge.get", {**ITEM, "explain": "facets"}, "/facet_explain", False),
        ("knowledge.get", ITEM, "/facets/owner", False),
        ("knowledge.get", {**ITEM, "fresh": True}, "/sections", False),
        (
            "knowledge.get",
            {"namespace": "docs", "items": [{"source_uri": "doc:runbook-7"}]},
            "/items",
            False,
        ),
        ("knowledge.get", {**ITEM, "lines": {"start": 1, "end": 9}}, "/sections", True),
        ("knowledge.get", {**ITEM, "include_turns": False}, "/sections", True),
        ("knowledge.get", ITEM, "/sections", True),
        ("knowledge.search", {**SEARCH, "expand": {"links": {}}}, "/results", False),
        ("knowledge.search", {**SEARCH, "order": "recent"}, "/results", False),
        ("knowledge.search", {**SEARCH, "namespace_scope": "all_mine"}, "/results", False),
        ("knowledge.search", {**SEARCH, "sources": ["wiki"]}, "/results", False),
        (
            "knowledge.search",
            {**SEARCH, "live_sources": [{"namespace": "docs", "name": "tickets"}]},
            "/results",
            False,
        ),
        (
            "knowledge.search",
            {**SEARCH, "order": "relevance", "namespace_scope": "this"},
            "/results",
            True,
        ),
        ("knowledge.search", {**SEARCH, "expand": {}}, "/results", True),
    ],
)
def test_a_check_of_what_its_op_answers_only_now_reads_the_present(
    op: str, arguments: dict[str, Any], pointer: str, timed: bool
) -> None:
    """With `known_as_of`, the server leaves links and facets out of `knowledge.get` (it
    names `links` and `explain` in `ignored_args`) and refuses `fresh`, and refuses linked
    items, an order by date, every namespace, live sources and a filter by source on
    `knowledge.search`: such a check is sent without it, and its row says `live`. A text
    range is read at the recorded time."""
    OPERATIONS_BY_NAME[op].input_model.model_validate({**arguments, "org": "acme"})
    capabilities = json.loads((FIXTURES / "answers.json").read_text())["capabilities"]
    served = Capabilities.from_response(capabilities, None).ops
    sent: list[dict[str, Any]] = []

    async def call(op: str, body: dict[str, Any], page: int) -> tuple[dict[str, Any], str]:
        sent.append(body)
        return {}, f"r{page}"

    check = exposure(op, arguments, pointer)
    row = asyncio.run(signals.run_check(call, served, check, RECORDED))
    assert ("known_as_of" in sent[0], row.as_of) == (timed, RECORDED if timed else "live")
    # A search reads the namespace it names unless the check widens it, timed or live, as
    # the server's default for an agent token does only at a past time (a live search of a
    # collection also reads the collections inside it).
    scope = arguments.get("namespace_scope", "this") if op == "knowledge.search" else None
    assert sent[0].get("namespace_scope") == scope


def documented_check() -> dict[str, Any]:
    """The check line `docs/benchmarks/running.md` gives as its example."""
    text = DOCS.read_text()
    start = text.index("```json\n", text.index("**Checks.**")) + len("```json\n")
    return json.loads(text[start : text.index("```", start)])


async def test_the_documented_check_runs_against_a_server_that_reads_links_now(
    srv: ParityServer, tmp_path: Path
) -> None:
    """The fake answers a past-time read as the server does, so a check sent with
    `known_as_of` would stop the run (links) or give an error row (linked hits)."""
    example = documented_check()
    assert example["request"] == check_line("links-1")["request"]
    linked = check_line("exposure-1")
    linked["id"] = "exposure-linked"
    linked["request"]["arguments"]["expand"] = {"links": {}}
    queries = [x for x in lines() if x.get("kind") != "check"]
    assert await run(tmp_path, recording=write(tmp_path, *queries, example, linked)) == 1
    got = {k: (r["state"], r["as_of"]) for k, r in rows(tmp_path).items()}
    assert got == {"links-1": ("compared", "live"), "exposure-linked": ("compared", "live")}
    assert not [b for _, b, _ in check_requests(srv) if "known_as_of" in b]


def labelled(tmp_path: Path, srv: ParityServer, principal: str) -> Path:
    """The fixture's queries and one check under `principal`, which the server answers for
    the default token as it answers `links-1` for the bot."""
    check = a_check(id="links-9", principal=principal)
    srv.answers["checks"][TOKENS["DEFAULT_TOKEN"]] = srv.answers["checks"][TOKENS["BOT_TOKEN"]]
    return write(tmp_path, *[x for x in lines() if x.get("kind") != "check"], check)


async def test_checks_run_under_the_labels_read_only_token(
    srv: ParityServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await run(tmp_path)
    token_of = {"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]}
    sent = {h["x-request-id"]: h["authorization"] for _, _, h in check_requests(srv)}
    for r in rows(tmp_path).values():
        assert [sent[rid] for rid in r["request_ids"]] == [f"Bearer {token_of[r['principal']]}"]
    # A label whose token holds more than viewer refuses the run before any request.
    srv.requests.clear()
    monkeypatch.setenv("AUDITOR_TOKEN", "auditor-writer-token")
    srv.answers["whoami"]["auditor-writer-token"] = {"authenticated": True, "roles": ["writer"]}
    path = labelled(tmp_path, srv, "auditor")
    auditor = ("--principal-token", "auditor=env:AUDITOR_TOKEN")
    assert await run(tmp_path / "writer", *auditor, recording=path) == 1
    assert set(srv.paths()) == {"/v1/whoami"}
    # A label with no token reads under the default token, and the report says so.
    srv.requests.clear()
    default = TOKENS["DEFAULT_TOKEN"]
    assert await run(tmp_path, recording=path, default_token=default) == 1
    d = json.loads(written(tmp_path)[0])
    assert {"label": "auditor", "token": "default"} in d["principals"]
    (row,) = d["signals"]["rows"]
    assert (row["principal"], row["state"]) == ("auditor", "compared")
    assert [h["authorization"] for _, _, h in check_requests(srv)] == [f"Bearer {default}"]


def answering(srv: ParityServer, path: str, change: Any) -> None:
    """An override that passes each scripted answer of `path` through `change`."""

    def override(p: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if p != path:
            return None
        return change(body, srv.answer(p, body, token).json())

    srv.override = override


def graph_cut(body: dict[str, Any], answer: dict[str, Any], cursor: str) -> dict[str, Any]:
    """`answer` with its graph cut at the node cap, as the server cuts it: the `next` call
    reads the same item's links on from `cursor`."""
    links = {**body["links"], "cursor": cursor}
    nxt = {"op": "knowledge.get", "arguments": {**ITEM, "links": links}}
    graph = {**answer["graph"], "truncated": True, "cut": {"reason": "nodes", "next": nxt}}
    cut = {**answer, "graph": graph}
    OPERATIONS_BY_NAME["knowledge.get"].output_model.model_validate(cut)
    return cut


async def test_a_cut_figure_is_incomplete_never_equal(srv: ParityServer, tmp_path: Path) -> None:
    def paged(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
        if "links" not in body:
            return httpx.Response(200, json=answer)
        page = int(body["links"].get("cursor", "c0")[1:])
        return httpx.Response(200, json=graph_cut(body, answer, f"c{page + 1}"))

    answering(srv, "/v1/knowledge.get", paged)
    await run(tmp_path)
    links = rows(tmp_path)["links-1"]
    assert links["state"] == "incomplete"
    assert len(links["request_ids"]) == signals.CHECK_PAGES_MAX
    pages = [b for p, b, _ in check_requests(srv) if p == "/v1/knowledge.get"]
    # Each page reads on from the cursor the graph's cut named.
    assert [b["links"].get("cursor") for b in pages] == [None, *(f"c{n}" for n in range(1, 10))]
    assert not [b for b in pages if "known_as_of" in b]
    # Each page's edges are counted: ten pages of two `blocks` links.
    assert links["figures"]["by_relation"]["blocks"]["loom"] == 2 * signals.CHECK_PAGES_MAX

    def cut(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
        calls = [{**call, "truncated": True} for call in answer["calls"]]
        return httpx.Response(200, json={**answer, "calls": calls})

    answering(srv, "/v1/live.query", cut)
    await run(tmp_path)
    d = json.loads(written(tmp_path)[0])
    same = rows(tmp_path)["named-read-1"]
    # The figure equals the baseline's, and the cut answer still does not count as equal.
    assert (same["state"], same["figures"]["equivalent"]) == ("incomplete", True)
    summary = d["signals"]["summary"]["named_read"]
    assert (summary["compared"], summary["incomplete"], summary["equivalent"]) == (0, 2, 0)


def edge(source: str, to: str, relation: str) -> dict[str, Any]:
    """A link of `source` to `to`, as `knowledge.get` lists it."""
    return {
        "from": source,
        "to": to,
        "relation": relation,
        "direction": "out",
        "authority": "strong",
        "basis": "declared",
        "asserters": ["sync"],
        "hop": 1,
    }


def node(address: str) -> dict[str, Any]:
    return {"address": address, "kind": "document", "namespace": "docs", "state": "live", "hop": 1}


def read(
    check: signals.RecordedCheck, *answers: dict[str, Any]
) -> tuple[signals.SignalRow, list[dict[str, Any]]]:
    """The check's row, read from `answers` one page each, and the bodies it sent."""
    sent: list[dict[str, Any]] = []

    async def call(op: str, body: dict[str, Any], page: int) -> tuple[dict[str, Any], str]:
        sent.append(body)
        return copy.deepcopy(answers[page]), f"r{page}"

    return asyncio.run(signals.run_check(call, {}, check, RECORDED)), sent


def scripted_answer(token: str, op: str) -> dict[str, Any]:
    """The first answer the fake server scripts for `op` under `token`."""
    scripted = json.loads((FIXTURES / "answers.json").read_text())["checks"]
    answer: dict[str, Any] = scripted[TOKENS[token]][op][0]["answer"]
    return answer


def test_a_graph_cut_is_read_on_and_the_answers_own_cut_is_not() -> None:
    """A graph cut at the node cap is read on to its last page, whose figure is whole, every
    page sent for the check's audience and each node counted once; the answer's own
    `truncated` and `cut.next` say its text was cut, and the graph names a cut of its own,
    so a figure under a whole graph is compared after one request."""
    check = signals.parse_check(check_line("links-1"))
    first = scripted_answer("BOT_TOKEN", "knowledge.get")
    body = check_line("links-1")["request"]["arguments"]
    nxt = {"op": "knowledge.get", "arguments": {**ITEM, "links": body["links"], "reply_offset": 9}}
    texts = {**first, "truncated": True, "cut": {"reason": "reply_budget", "next": nxt}}
    OPERATIONS_BY_NAME["knowledge.get"].output_model.model_validate(texts)

    row, sent = read(check, graph_cut(body, first, "c1"), first)
    assert (row.state, row.request_ids) == ("compared", ("r0", "r1"))
    assert sent[1] == {**ITEM, "links": {**body["links"], "cursor": "c1"}}
    assert row.figures["by_relation"]["blocks"]["loom"] == 4
    row, sent = read(check, texts)
    assert (row.state, len(sent)) == ("compared", 1)
    # The server lists the item on every page, and `doc:runbook-6`, linked from both pages,
    # on each: 6 nodes, then 1 more.
    seed, nodes = first["graph"]["nodes"][0], [node("doc:runbook-6"), node("doc:runbook-10")]
    edges = [edge(seed["address"], n["address"], "cites") for n in nodes]
    last = {**first, "graph": {"nodes": [seed, *nodes], "edges": edges}}
    OPERATIONS_BY_NAME["knowledge.get"].output_model.model_validate(last)
    audience = {"audience": "group:support"}
    heard = exposure("knowledge.get", {**body, **audience}, "/graph/nodes")
    row, sent = read(heard, graph_cut(body, first, "c1"), last)
    assert (row.state, row.figures["loom"]) == ("compared", 7)
    # The graph's `cut.next` names no audience: every page reads for the check's.
    assert sent[1] == {**ITEM, "links": {**body["links"], "cursor": "c1"}, **audience}


def test_a_node_cut_on_a_graph_read_on_is_still_a_cut() -> None:
    """A graph read on from is cut by its node cap, which the next page reads past, and also
    by a hub it lists, whose links no later page lists: the figure is incomplete."""
    check = signals.parse_check(check_line("links-1"))
    first = scripted_answer("BOT_TOKEN", "knowledge.get")
    body = check_line("links-1")["request"]["arguments"]
    page = copy.deepcopy(graph_cut(body, first, "c1"))
    hub = page["graph"]["nodes"][-1]
    walk = {"op": "knowledge.get", "arguments": {**ITEM, "source_uri": hub["address"]}}
    hub |= {"hub": True, "truncated": True, "cut": {"reason": "hub", "next": walk}}
    OPERATIONS_BY_NAME["knowledge.get"].output_model.model_validate(page)
    row, _ = read(check, page, first)
    assert (row.state, row.request_ids) == ("incomplete", ("r0", "r1"))


@pytest.mark.parametrize(
    "cut",
    [
        # The rows past the reply budget, from the stored handle.
        {"reason": "reply_budget", "next": {"handle": "h1", "offset": 2, "limit": 2}},
        # A reduced call capped by its plan's limit: every group again, under a wider one.
        {
            "reason": "limit",
            "next": {"handle": "h1", "reduce": {"group_by": ["zone"], "limit": 10}},
        },
    ],
)
def test_a_cut_live_call_is_incomplete_and_not_read_on(cut: dict[str, Any]) -> None:
    """A `live.query` call's `next` reads a stored handle's page or reads every group again,
    and the answer says it was cut whatever page is read: the row is incomplete after one
    request."""
    answer = scripted_answer("BOT_TOKEN", "live.query")
    (call,) = answer["calls"]
    nxt = {"op": "live.query", "arguments": cut["next"]}
    cut_call = {**call, "truncated": True, "cut": {**cut, "next": nxt}}
    cut_answer = {**answer, "truncated": True, "calls": [cut_call]}
    OPERATIONS_BY_NAME["live.query"].output_model.model_validate(cut_answer)
    row, sent = read(signals.parse_check(check_line("named-read-1")), cut_answer)
    assert (row.state, len(sent), row.figures["loom_rows"]) == ("incomplete", 1, 2)


@pytest.mark.parametrize(("cut", "state"), [(False, "compared"), (True, "incomplete")])
def test_a_hits_links_are_counted_through_their_edge_and_their_cut_is_a_cut(
    cut: bool, state: str
) -> None:
    """A hit served under `expand.links` lists each link as `{edge, node}`, counted by
    `/edge/relation`, and names the links past its `linked` in `linked_cut` beside it,
    whose `next` reads them with `knowledge.get`: the figure is incomplete, never equal."""
    found = scripted_answer("PERSON_TOKEN", "knowledge.search")
    hit = dict(found["results"][0])
    hit["linked"] = [
        {"edge": edge(hit["source_uri"], a, "blocks"), "node": node(a)}
        for a in ("doc:release-8", "doc:release-9")
    ]
    if cut:
        item = {"namespace": "docs", "source_uri": hit["source_uri"]}
        nxt = {"op": "knowledge.get", "arguments": {**item, "links": {"limit": 2, "cursor": "c1"}}}
        hit["linked_cut"] = {"reason": "limit", "remaining": 3, "next": nxt}
    answer = {**found, "results": [hit]}
    OPERATIONS_BY_NAME["knowledge.search"].output_model.model_validate(answer)
    line = {
        **check_line("exposure-1"),
        "signal": "links",
        "request": {"op": "knowledge.search", "arguments": {**SEARCH, "expand": {"links": {}}}},
        "figure": {
            "pointer": "/results/0/linked",
            "key": "/edge/relation",
            "baseline": {"blocks": 2},
        },
    }

    async def call(op: str, body: dict[str, Any], page: int) -> tuple[dict[str, Any], str]:
        return copy.deepcopy(answer), f"r{page}"

    row = asyncio.run(signals.run_check(call, {}, signals.parse_check(line), RECORDED))
    assert (row.state, row.figures["relations_equal"], row.request_ids) == (state, 1, ("r0",))


def checked(check_id: str, **changed: Any) -> signals.SignalRow:
    """The row of a fixture check read in one page: the answer the fake server scripts for
    it, with `changed` laid over it."""
    check = signals.parse_check(check_line(check_id))
    token = "BOT_TOKEN" if check.principal == "bot" else "PERSON_TOKEN"
    answer = {**scripted_answer(token, check.op), **changed}

    async def call(op: str, body: dict[str, Any], page: int) -> tuple[dict[str, Any], str]:
        return copy.deepcopy(answer), f"r{page}"

    return asyncio.run(signals.run_check(call, {}, check, RECORDED))


@pytest.mark.parametrize(
    ("check_id", "changed", "state"),
    [
        ("links-1", {}, "compared"),
        ("facets-1", {"complete": False}, "incomplete"),
        # entity.history's cursor pages its decisions and joins, never its matches.
        ("persons-1", {"next_cursor": "c2"}, "compared"),
        # entity.history lists at most 20 matches, and says nothing when more match.
        ("persons-1", {"matches": [{"name": f"p{n}"} for n in range(20)]}, "incomplete"),
        ("persons-1", {"matches": [{"name": f"p{n}"} for n in range(19)]}, "compared"),
        ("exposure-1", {"next_cursor": "c2"}, "incomplete"),
        ("exposure-1", {"coverage": {"complete": False}}, "incomplete"),
        ("links-1", {"history_coverage": {"complete": False}}, "incomplete"),
        # knowledge.get's `coverage` is its extraction report, its `complete` the text's pages.
        ("links-1", {"coverage": {"complete": False}, "complete": False}, "compared"),
    ],
)
def test_each_op_says_its_answer_was_cut_its_own_way(
    check_id: str, changed: dict[str, Any], state: str
) -> None:
    assert checked(check_id, **changed).state == state


@pytest.mark.parametrize(
    ("call", "state", "error"),
    [
        (
            {"status": "rate_limited", "rows": None, "retry_after_s": 2.0},
            "error",
            "call rate_limited",
        ),
        (
            {"status": "unavailable", "reason": "breaker_open", "rows": None},
            "error",
            "call unavailable breaker_open",
        ),
        (
            {"status": "cut_off", "reason": "deadline", "rows": None},
            "error",
            "call cut_off deadline",
        ),
        # A call cut at its byte bound keeps the rows it read.
        ({"status": "cut_off", "reason": "bytes"}, "incomplete", ""),
    ],
)
def test_a_live_call_that_answered_no_rows_is_an_error_row(
    call: dict[str, Any], state: str, error: str
) -> None:
    (answered,) = scripted_answer("BOT_TOKEN", "live.query")["calls"]
    row = checked("named-read-1", calls=[{**answered, **call}])
    assert (row.state, row.error, row.figures == {}) == (state, error, state == "error")


async def test_a_refused_check_is_an_error_row(srv: ParityServer, tmp_path: Path) -> None:
    """A refused read is an error row naming the status and codes alone; an item the
    principal cannot read answers as missing, as `knowledge.get` answers it, so its figure
    is missing."""
    said = "the address doc:runbook-7 is held by another team"
    hidden = {"found": False, "source_uri": ITEM["source_uri"]}
    OPERATIONS_BY_NAME["knowledge.get"].output_model.model_validate(hidden)

    def refuse(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path == "/v1/entity.history":
            detail = {"code": "AUTH_INSUFFICIENT", "reason": "audience_required", "message": said}
            return httpx.Response(403, json={"detail": detail})
        if path == "/v1/knowledge.get" and "links" in body:
            return httpx.Response(200, json=hidden)
        return None

    srv.override = refuse
    assert await run(tmp_path) == 1
    got = rows(tmp_path)
    assert (got["links-1"]["state"], got["links-1"]["error"]) == ("error", "figure_missing")
    assert got["persons-1"]["error"] == "403 AUTH_INSUFFICIENT audience_required"
    assert got["persons-1"]["figures"] == {} and len(got["persons-1"]["request_ids"]) == 1
    others = {k: r["state"] for k, r in got.items() if k not in ("links-1", "persons-1")}
    assert set(others.values()) == {"compared"} and len(others) == 4
    for text in written(tmp_path):
        assert said not in text
    summary = json.loads(written(tmp_path)[0])["signals"]["summary"]
    assert (summary["links"]["errors"], summary["links"]["relations"]) == (1, 0)


def unlinked(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={**answer, "ignored_args": ["links"]})


def uncovered(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={k: v for k, v in answer.items() if k != "coverage"})


def reranked(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={**answer, "reranked_by": "acme-reranker"})


@pytest.mark.parametrize(
    ("path", "change", "said"),
    [
        (
            "/v1/knowledge.get",
            unlinked,
            "parity: not applied by this server: links; try again after the upgrade",
        ),
        (
            "/v1/knowledge.search",
            uncovered,
            "parity: not applied by this server: known_as_of; try again after the upgrade",
        ),
        (
            "/v1/knowledge.search",
            reranked,
            "check exposure-1: the server reranked though the replay sent rerank none",
        ),
    ],
)
async def test_not_applied_stops_the_run(
    srv: ParityServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    path: str,
    change: Any,
    said: str,
) -> None:
    def only_checks(body: dict[str, Any], answer: dict[str, Any]) -> httpx.Response:
        return change(body, answer) if is_check(path, body) else httpx.Response(200, json=answer)

    answering(srv, path, only_checks)
    assert await run(tmp_path) == 1
    assert said in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


async def test_a_run_interrupted_in_the_checks_names_the_checks_it_finished(
    srv: ParityServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task: list[asyncio.Task[Any]] = []

    def cancel(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path == "/v1/live.query":
            task[0].cancel()
        return None

    srv.override = cancel
    task.append(asyncio.ensure_future(run(tmp_path)))
    assert await task[0] == 130
    d = json.loads(written(tmp_path)[0])
    assert (d["complete"], d["phase"], d["finished"]) == (False, 2, 24)
    done = len(d["signals"]["rows"])
    assert done < 6
    said = f"interrupted after 24 of 24 queries; {done} of 6 checks; the report so far is in"
    assert said in capsys.readouterr().err


async def test_report_is_deterministic_and_name_free(srv: ParityServer, tmp_path: Path) -> None:
    await run(tmp_path)
    first = written(tmp_path)
    await run(tmp_path)
    assert written(tmp_path) == first
    for text in first:
        assert not [w for w in (*PERSONS, *FACET_VALUES, *CELLS, *TEXT) if w in text]
    await run(tmp_path, "--show-queries")
    shown, markdown = written(tmp_path)
    assert all(v in shown for v in FACET_VALUES)
    assert "zone-d" in shown and "zone-a" not in shown  # only the rows that differ
    assert not [w for w in (*PERSONS, *TEXT) if w in shown]
    assert not [w for w in (*PERSONS, *FACET_VALUES, *CELLS, *TEXT) if w in markdown]
    got = rows(tmp_path)
    assert got["facets-1"]["figures"]["detail"]["loom"] == {
        "in_review": 3,
        "shipped": 5,
        "triage": 1,
    }
    listed = got["links-1"]["figures"]["detail"]
    assert {r: [link["to"] for link in links] for r, links in listed.items()} == {
        "blocks": ["doc:runbook-8", "doc:runbook-9"],
        "duplicates": ["doc:runbook-6"],
        "relates_to": ["doc:incident-4", "doc:incident-5"],
    }
    # The checks are the recording's: a caller passes the recording alone.
    result = await replay.replay(
        read_recording(FIXTURES / "recording.jsonl"),
        read_id_map(FIXTURES / "idmap.csv"),
        base_url=BASE,
        tokens={"bot": TOKENS["BOT_TOKEN"], "person": TOKENS["PERSON_TOKEN"]},
        default_token=None,
        options=replay.ReplayOptions(k=3),
    )
    assert len(result.signals) == 6
    unsignalled = dataclasses.replace(result, signals=())
    assert report.verdict(result) == report.verdict(unsignalled) == "fail"
    assert report.gates(result) == report.gates(unsignalled)


def test_a_figure_with_no_value_prints_a_dash_in_the_markdown() -> None:
    """A persons row whose Loom side lists nobody has no precision, and a signal with no
    compared row has no headline: null in the JSON, `-` in the Markdown."""
    rows = [checked("persons-1", matches=[]), checked("facets-1", rows="malformed")]
    assert rows[0].figures["precision"] is None and rows[1].state == "error"
    block = {"rows": [dataclasses.asdict(r) for r in rows], "summary": signals.summary(rows)}
    markdown = "\n".join(report._signals(block))
    assert "None" not in markdown
    assert markdown.count("precision -, recall 0.0") == 2  # the row and the summary
    assert "| facets | 1 | 0 | 0 | 1 | agreement - |" in markdown


async def test_a_recording_without_checks_reports_no_signals(
    srv: ParityServer, tmp_path: Path
) -> None:
    path = write(tmp_path, *[x for x in lines() if x.get("kind") != "check"])
    await run(tmp_path, recording=path)
    report_json, markdown = written(tmp_path)
    assert json.loads(report_json)["signals"] == {"rows": [], "summary": {}}
    assert "## Signals" not in markdown
    assert "/v1/ops.capabilities" not in srv.paths()


def test_the_cli_and_the_harness_report_the_same_signals(srv: ParityServer, tmp_path: Path) -> None:
    flags = ["--recording", str(FIXTURES / "recording.jsonl"), "--map", str(FIXTURES / "idmap.csv")]
    flags += [*MAPPED, "--k", "3", "--server", BASE]
    assert cli.main(["parity", "run", *flags, "--out", str(tmp_path / "command")]) == 1
    assert baseline_replay.main([*flags, "--out", str(tmp_path / "harness")]) == 1
    blocks = [
        json.loads((tmp_path / name / "parity-report.json").read_text())["signals"]
        for name in ("command", "harness")
    ]
    assert blocks[0] == blocks[1]
    assert blocks[0] == json.loads((FIXTURES / "expected_report.json").read_text())["signals"]


@pytest.mark.parametrize(
    ("pointer", "found"),
    [
        ("", {"a/b": {"~k": [1, 2]}}),
        ("/a~1b/~0k/1", 2),
        ("/a~1b/~0k/2", signals.ABSENT),
        ("/a~1b/~0k/01", signals.ABSENT),
        # A digit outside ASCII is no array index.
        ("/a~1b/~0k/\u00b2", signals.ABSENT),
        ("/missing", signals.ABSENT),
    ],
)
def test_a_pointer_resolves_as_rfc_6901_reads_it(pointer: str, found: Any) -> None:
    assert signals.resolve({"a/b": {"~k": [1, 2]}}, pointer) == found


def test_persons_fold_to_one_address_and_empty_facets_agree() -> None:
    assert signals.person(" Entity:Person/Ada ") == signals.person("ADA") == "entity:person/ada"
    assert signals.person("entity:team/Core") == "entity:team/Core"
    answer = {"rows": []}

    async def call(op: str, body: dict[str, Any], page: int) -> tuple[dict[str, Any], str]:
        return copy.deepcopy(answer), f"r{page}"

    facets = signals.parse_check(
        {
            **check_line("facets-1"),
            "figure": {"pointer": "/rows", "baseline": {}},
        }
    )
    row = asyncio.run(signals.run_check(call, {}, facets, RECORDED))
    assert (row.state, row.figures["agreement"], row.as_of) == ("compared", 1.0, "live")
