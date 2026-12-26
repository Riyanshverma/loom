"""The served-status fixture without a server: the corpus and query files hold every
status a search must serve or hide, their rows keep clear of the conflict threshold on the
CI embedder, and the seeder's subcommands check and report what they should, against a
fake Loom and a fake ClickHouse."""

from __future__ import annotations

import csv
import itertools
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

import bench.retrieval_recall as retrieval_recall
import bench.served_status_fixture as ssf
from server.embedding.documents import document_vector
from server.embedding.fake import FakeNGramEmbedder
from server.llm import customer
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.temporal_sql import (
    LIVE_STATUSES,
    PROPOSED_STATUS,
    SERVED_STATUSES,
    SUPERSEDED_STATUS,
)

STEPS = ssf.load_steps()
QUERIES = json.loads((ssf.FIXTURE / "queries.json").read_text())["questions"]
REPLAY = json.loads((ssf.FIXTURE / "replay_only.json").read_text())["questions"]
CONFLICT_THRESHOLD = ssf.REGISTER_EXTRA["conflict_threshold"]
MARGIN = 0.03


def _final_rows(steps: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """(key, session_id) -> the status the file expects once every step has run."""
    rows: dict[tuple[str, str], str] = {}
    for s in steps:
        session = ssf._session(s)
        if s["op"] == "set":
            rows[(s["key"], session)] = s["expect_status"]
        elif s["op"] == "move":
            rows[(s["key"], session)] = s["expect_status"]
            rows[(s["to_key"], session)] = s.get("expect_to_status", "active")
    return rows


FINAL = _final_rows(STEPS)
CORPUS_KEYS = {k for k, _ in FINAL}


def _moves() -> list[dict[str, Any]]:
    return [s for s in STEPS if s["op"] == "move"]


def _duplicate_classes() -> dict[str, list[dict[str, Any]]]:
    """Each duplicate class's stale-mirror-bearing steps: run restatements are set steps
    under a run_id, moved keys and orphans are move steps."""
    return {
        "restatement": [s for s in STEPS if s["op"] == "set" and s.get("run_id")],
        "moved": [s for s in _moves() if not ssf.is_orphan(s)],
        "orphan": [s for s in _moves() if ssf.is_orphan(s)],
    }


# ---------------------------------------------------------------- the corpus


def test_every_status_a_read_judges_has_five_rows() -> None:
    counts = Counter(FINAL.values())
    for status in (*LIVE_STATUSES, SUPERSEDED_STATUS, PROPOSED_STATUS):
        assert counts[status] >= 5, status
    assert counts["active"] >= 200
    allowed = {*LIVE_STATUSES, SUPERSEDED_STATUS, PROPOSED_STATUS, "deleted"}
    assert set(counts) <= allowed
    deleted = {(s["key"], ssf._session(s)) for s in STEPS if s["op"] == "delete"}
    for s in _moves():
        if ssf.is_orphan(s):
            assert (s["to_key"], ssf._session(s)) in deleted
    assert {r for r, status in FINAL.items() if status == "deleted"} == deleted


def test_each_duplicate_class_has_stale_and_current_mirrors_and_a_query() -> None:
    queries = {q.get("target") for q in QUERIES}
    replay = {q.get("target") for q in REPLAY}
    for name, steps in _duplicate_classes().items():
        stale = [s for s in steps if s.get("stale_mirror")]
        assert len(stale) >= 5, name
        assert len(steps) - len(stale) >= 2, name
        aimed = queries | replay if name == "orphan" else queries
        assert any(s["key"] in aimed for s in stale), name
        for s in steps:
            assert FINAL[(s["key"], ssf._session(s))] == "duplicate", s["key"]
    assert not [s for s in STEPS if s.get("stale_mirror") and s["op"] == "delete"]


def test_gold_keys_are_served_rows_and_targets_are_corpus_keys() -> None:
    served = {k for (k, _), status in FINAL.items() if status in SERVED_STATUSES}
    assert len(QUERIES) >= 40
    for q in QUERIES:
        assert q["gold_keys"], q["query"]
        assert set(q["gold_keys"]) <= served, q["query"]
    for q in REPLAY:
        assert q["gold_keys"] == [], q["query"]
        assert q.get("target") in CORPUS_KEYS, q["query"]
    for q in QUERIES:
        assert q.get("target", next(iter(q["gold_keys"]))) in CORPUS_KEYS, q["query"]
    queries = [q["query"] for q in QUERIES + REPLAY]
    assert len(queries) == len(set(queries))
    # retrieval_recall matches gold keys by substring
    for gold in {g for q in QUERIES for g in q["gold_keys"]}:
        assert not [k for k in CORPUS_KEYS if k != gold and gold in k], gold


def test_steps_name_rows_the_file_wrote_before() -> None:
    seen: set[tuple[str, str]] = set()
    facts: set[str] = set()
    moved_to: set[tuple[str, str]] = set()
    sessions: dict[str, list[str]] = {}
    for s in STEPS:
        session = ssf._session(s)
        if s["op"] == "set":
            assert (s["key"], session) not in seen, s["key"]
            if s.get("proposed"):
                assert s["key"] not in facts, s["key"]
            else:
                facts.add(s["key"])
            seen.add((s["key"], session))
            sessions.setdefault(s["key"], []).append(s.get("session_id", ""))
        elif s["op"] == "move":
            assert (s["key"], session) in seen, s["key"]
            assert (s["to_key"], session) not in seen, s["to_key"]
            seen.add((s["to_key"], session))
            moved_to.add((s["to_key"], session))
        else:
            assert s["op"] == "delete"
            assert set(s) <= {"op", "key", "session_id"}
            assert (s["key"], session) in moved_to, s["key"]
    superseded = {k for (k, _), status in FINAL.items() if status == SUPERSEDED_STATUS}
    for key in superseded:
        named = sessions[key]
        assert len(named) == 2 and all(named) and named[0] != named[1], key
    for s in _moves():
        source = next(x for x in STEPS if x["op"] == "set" and x["key"] == s["key"])
        assert source["expect_status"] == s["expect_status"] == "duplicate", s["key"]
    for key in CORPUS_KEYS:
        assert key.startswith("ssf-") and len(key) == len("ssf-act-001"), key


async def test_pairs_clear_the_conflict_threshold_and_the_rest_stay_below() -> None:
    embedder = FakeNGramEmbedder(dim=1024)
    rows: list[tuple[str, str]] = []
    for s in STEPS:
        if s["op"] in ("set", "move"):
            rows.append((s["to_key"] if s["op"] == "move" else s["key"], s["value"]))
    with customer.system():
        vecs = [
            await document_vector(
                embedder, embedding_texts("semantic", v, json.dumps(v), k)[1], path="memory"
            )
            for k, v in rows
        ]
    pairs = set()
    values = {k: v for k, v in rows}
    for s in STEPS:
        if s["op"] == "set" and s.get("run_id"):
            canonical = next(k for k, v in rows if v == s["value"] and k != s["key"])
            pairs.add(frozenset((s["key"], canonical)))
    conflicted = [k for (k, _), status in FINAL.items() if status == "conflicted"]
    for a, b in itertools.combinations(conflicted, 2):
        if values[a].split(" ", 1)[1] == values[b].split(" ", 1)[1]:
            pairs.add(frozenset((a, b)))
    assert set(conflicted) <= {k for p in pairs for k in p}
    for (i, (ka, _)), (j, (kb, _)) in itertools.combinations(enumerate(rows), 2):
        if ka == kb:
            continue
        cos = sum(x * y for x, y in zip(vecs[i], vecs[j], strict=True))
        if frozenset((ka, kb)) in pairs:
            assert cos >= CONFLICT_THRESHOLD + MARGIN, (ka, kb, cos)
        else:
            assert cos <= CONFLICT_THRESHOLD - MARGIN, (ka, kb, cos)


@pytest.mark.parametrize("name", ["queries.json", "replay_only.json"])
def test_query_files_load_under_retrieval_recall(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    ops: list[str] = []

    def search(_client: Any, _url: str, _token: str, body: dict[str, Any], op: str) -> Any:
        sent.append(body)
        ops.append(op)
        return {"results": []}, ""

    monkeypatch.setattr(retrieval_recall, "search", search)
    out = tmp_path / "out.csv"
    argv = ["retrieval_recall", "--dataset", str(ssf.FIXTURE / name), "--token", "t"]
    argv += ["--org", "o", "--namespace", "n", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    assert retrieval_recall.main() == 0
    questions = json.loads((ssf.FIXTURE / name).read_text())["questions"]
    assert [b["query"] for b in sent] == [q["query"] for q in questions]
    assert {(b["org"], b["namespace"]) for b in sent} == {("o", "n")}
    assert set(ops) == {"memory.search"}
    with out.open() as fh:
        assert len(list(csv.DictReader(fh))) == len(questions)


# ---------------------------------------------------------------- a fake Loom


class FakeLoom:
    """Answers the ops the seeder sends, from the corpus's own expectations."""

    def __init__(self, steps: list[dict[str, Any]], questions: list[dict[str, Any]]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.status = dict(_final_rows(steps))
        self.ids: dict[str, tuple[str, str]] = {}
        live, orphans = ssf.stale_targets(steps)
        self.dedup = {"mirror_stale": len(live), "orphans": ssf.orphan_count(steps)}
        moved = {s["key"] for s in steps if s["op"] == "move"}
        orphan_keys = {k for k, _ in orphans}
        self.target = {q["query"]: q.get("target", "") for q in questions}
        self.seated = {k for k, _ in live if k in moved}
        self.orphans = orphan_keys
        self.register_fails = False
        # memory.statuses answers this many times without the newest three writes
        self.unprojected = 0

    def _id(self, key: str, session: str) -> str:
        mid = f"00000000-0000-0000-0000-{len(self.ids):012d}"
        self.ids[mid] = (key, session)
        return mid

    def handler(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.calls.append((op, body))
        if op == "namespace.register" and self.register_fails:
            return httpx.Response(403, json={"detail": "no"})
        out: dict[str, Any] = {}
        if op == "memory.set":
            out = {"memory_id": self._id(body["memory_key"], body["session_id"])}
        elif op == "memory.move":
            out = {"memory_id": self._id(body["to_key"], body["session_id"])}
        elif op == "memory.statuses":
            ids = body["memory_ids"]
            if self.unprojected:
                self.unprojected -= 1
                newest = sorted(self.ids)[-3:]
                ids = [m for m in ids if m not in newest]
            out = {"rows": [{"memory_id": m, "status": self.status[self.ids[m]]} for m in ids]}
        elif op == "memory.dedup_collapse":
            out = dict(self.dedup)
        elif op == "memory.search":
            out = {"results": self._hits(body)}
        return httpx.Response(200, json=out)

    def _hits(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        target = self.target.get(body["query"], "")
        if target in self.seated:
            return [{"memory_key": "ssf-dst-x", "session_id": "-", "resolved_from": target}]
        if target in self.orphans and body.get("include_duplicates"):
            return [{"memory_key": target, "session_id": "-"}]
        return [{"memory_key": "ssf-act-001", "session_id": "-"}]

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


class FakeClickHouse:
    """The mirror rows of the stale targets; `command` runs the restamp insert."""

    class Result:
        column_names = ("agent", "user_id", "session_id", "memory_key", "status")

        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self.result_rows = rows

    def __init__(self, steps: list[dict[str, Any]]) -> None:
        live, orphans = ssf.stale_targets(steps)
        self.mirror = {ssf._identity(k, s): "duplicate" for k, s in live + orphans}
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.restamps = True

    def query(self, sql: str, parameters: dict[str, Any]) -> Result:
        keys = set(parameters["keys"])
        return self.Result([(*i, st) for i, st in self.mirror.items() if i[3] in keys])

    def command(self, sql: str, parameters: dict[str, Any]) -> None:
        self.commands.append((sql, parameters))
        if self.restamps:
            for ident in map(tuple, parameters["ids"]):
                if self.mirror.get(ident) == "duplicate":
                    self.mirror[ident] = "active"


async def _no_sleep(_s: float) -> None:
    return None


async def _seed(
    loom: FakeLoom, ch: FakeClickHouse, state: Path, wait_s: float = 0.0, **kw: Any
) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(loom.handler)) as client:
        post = ssf.poster(client, "http://loom.test", "t")
        return await ssf.seed(
            post,
            ch,
            state,
            org="o",
            base_url="http://loom.test",
            steps=STEPS,
            questions=QUERIES + REPLAY,
            wait_s=wait_s,
            sleep=_no_sleep,
            **kw,
        )


@pytest.fixture
def loom() -> FakeLoom:
    return FakeLoom(STEPS, QUERIES + REPLAY)


@pytest.fixture
def ch() -> FakeClickHouse:
    return FakeClickHouse(STEPS)


async def test_seed_writes_checks_and_records_a_copy(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    assert await _seed(loom, ch, state_path) == 0
    ops = loom.ops()
    assert ops[0] == "namespace.register"
    register = loom.calls[0][1]
    assert register["default_conflict_policy"] == "newest_wins"
    assert register["conflict_threshold"] == 0.85
    writes = [
        (op, b) for op, b in loom.calls if op in ("memory.set", "memory.move", "memory.delete")
    ]
    assert len(writes) == len(STEPS)
    for step, (op, body) in zip(STEPS, writes, strict=True):
        assert op == f"memory.{step['op']}"
        assert body["session_id"] == step.get("session_id", "-")
        assert body["namespace"] == register["namespace"]
        if op == "memory.set":
            assert body["memory_key"] == step["key"]
            assert body["run_id"] == step.get("run_id", "-")
            assert body.get("proposed", False) == step.get("proposed", False)
        elif op == "memory.move":
            assert (body["from_key"], body["to_key"]) == (step["key"], step["to_key"])
        else:
            assert body["memory_key"] == step["key"]
    # the restamp: one insert of an `active` copy at version + 1, of every stale row
    [(sql, params)] = ch.commands
    assert "'active' AS status" in sql and "version + 1 AS version" in sql
    live, orphans = ssf.stale_targets(STEPS)
    assert sorted(map(tuple, params["ids"])) == sorted(
        ssf._identity(k, s) for k, s in live + orphans
    )
    assert set(ch.mirror.values()) == {"active"}
    assert "erasure.request" not in ops
    state = json.loads(state_path.read_text())
    assert state["namespace"] == register["namespace"]
    assert state["orphans"] == ssf.orphan_count(STEPS)
    assert len(state["rows"]) == len(FINAL)
    assert {(r["key"], r["session_id"]): r["expect_status"] for r in state["rows"]} == FINAL
    assert state["stale_live"] == live and state["stale_orphans"] == orphans


async def _fails(loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any) -> str:
    state_path = tmp_path / "state.json"
    assert await _seed(loom, ch, state_path) == 1
    assert not state_path.exists()
    erasures = [b for op, b in loom.calls if op == "erasure.request"]
    assert len(erasures) == 1
    namespace = loom.calls[0][1]["namespace"]
    assert json.loads(erasures[0]["scope_value"])["namespaces"] == [namespace]
    return str(capsys.readouterr().out)


async def test_seed_fails_on_a_status_the_file_does_not_expect(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    loom.status[("ssf-dup-001", "-")] = "active"
    loom.status[("ssf-gon-001", "-")] = "active"
    out = await _fails(loom, ch, tmp_path, capsys)
    assert "ssf-dup-001 (-): active, expected duplicate" in out
    assert "ssf-gon-001 (-): active, expected deleted" in out
    assert not ch.commands


async def test_seed_waits_for_rows_memory_statuses_does_not_hold_yet(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path
) -> None:
    loom.unprojected = 2
    assert await _seed(loom, ch, tmp_path / "state.json", wait_s=60.0) == 0
    assert [op for op, _ in loom.calls].count("memory.statuses") == 3


async def test_seed_fails_when_the_restamped_mirror_does_not_read_active(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    ch.restamps = False
    out = await _fails(loom, ch, tmp_path, capsys)
    assert "do not read active" in out


async def test_seed_fails_when_a_mirror_never_says_duplicate(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    ch.mirror[ssf._identity("ssf-mov-001", "-")] = "active"
    out = await _fails(loom, ch, tmp_path, capsys)
    assert "never said duplicate: ssf-mov-001 (active)" in out
    assert not ch.commands


@pytest.mark.parametrize("field", ["mirror_stale", "orphans"])
async def test_seed_fails_when_dedup_collapse_counts_differ(
    field: str, loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    loom.dedup[field] += 1
    out = await _fails(loom, ch, tmp_path, capsys)
    assert f"{field}={loom.dedup[field]}" in out


async def test_seed_fails_when_a_moved_key_is_not_seated(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    loom.seated.discard("ssf-mov-001")
    out = await _fails(loom, ch, tmp_path, capsys)
    assert "no hit seated for ssf-mov-001" in out


async def test_seed_fails_when_an_orphan_is_served_or_missing(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path, capsys: Any
) -> None:
    served = loom._hits

    def hits(body: dict[str, Any]) -> list[dict[str, Any]]:
        target = loom.target.get(body["query"], "")
        if target == "ssf-orp-001" and not body.get("include_duplicates"):
            return [{"memory_key": "ssf-orp-001", "session_id": "-"}]
        if target == "ssf-orp-002" and body.get("include_duplicates"):
            return []
        return served(body)

    loom._hits = hits  # type: ignore[method-assign]
    out = await _fails(loom, ch, tmp_path, capsys)
    assert "the orphan ssf-orp-001 was served" in out
    assert "ssf-orp-002 missing under include_duplicates" in out


async def test_a_refused_registration_writes_nothing(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path
) -> None:
    loom.register_fails = True
    state_path = tmp_path / "state.json"
    assert await _seed(loom, ch, state_path) == 1
    assert loom.ops() == ["namespace.register"]
    assert not state_path.exists() and not ch.commands


# ---------------------------------------------------------------- verify, erase


def _main(argv: list[str], loom: FakeLoom) -> int:
    """Run the CLI against the fake Loom, as a new process would, from its arguments."""
    return ssf.main(argv, transport=httpx.MockTransport(loom.handler))


async def _seeded(loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path) -> Path:
    state_path = tmp_path / "state.json"
    assert await _seed(loom, ch, state_path) == 0
    return state_path


def test_verify_reads_the_state_file_and_fails_on_a_moved_status(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path
) -> None:
    import asyncio

    state_path = asyncio.run(_seeded(loom, ch, tmp_path))
    fresh = FakeLoom(STEPS, QUERIES + REPLAY)
    fresh.ids = dict(loom.ids)
    assert _main(["verify", "--state", str(state_path)], fresh) == 0
    fresh.status[("ssf-pro-001", "-")] = "active"
    assert _main(["verify", "--state", str(state_path)], fresh) == 1
    fresh.status[("ssf-pro-001", "-")] = "proposed"
    for field in ("mirror_stale", "orphans"):
        fresh.dedup[field] -= 1
        assert _main(["verify", "--state", str(state_path)], fresh) == 1
        fresh.dedup[field] += 1
    namespace = json.loads(state_path.read_text())["namespace"]
    assert {b["namespace"] for _, b in fresh.calls} == {namespace}


def test_erase_sends_one_erasure_for_the_recorded_namespace(
    loom: FakeLoom, ch: FakeClickHouse, tmp_path: Path
) -> None:
    import asyncio

    state_path = asyncio.run(_seeded(loom, ch, tmp_path))
    fresh = FakeLoom(STEPS, QUERIES + REPLAY)
    assert _main(["erase", "--state", str(state_path)], fresh) == 0
    [(op, body)] = fresh.calls
    assert op == "erasure.request"
    namespace = json.loads(state_path.read_text())["namespace"]
    assert json.loads(body["scope_value"])["namespaces"] == [namespace]


# ---------------------------------------------------------------- compare, recall


def _csv(path: Path, rows: list[dict[str, str]]) -> Path:
    cols = ["query", "gold_keys", "hit_rank", "reciprocal_rank", "error", "returned"]
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    return path


def test_compare_fails_on_a_reordered_list(tmp_path: Path, capsys: Any) -> None:
    a = _csv(
        tmp_path / "a.csv",
        [{"query": "q1", "returned": "k1|k2"}, {"query": "q2", "returned": "k3"}],
    )
    same = _csv(
        tmp_path / "b.csv",
        [{"query": "q2", "returned": "k3"}, {"query": "q1", "returned": "k1|k2"}],
    )
    assert ssf.compare(a, same) == 0
    swapped = _csv(
        tmp_path / "c.csv",
        [{"query": "q1", "returned": "k2|k1"}, {"query": "q2", "returned": "k3"}],
    )
    capsys.readouterr()
    assert ssf.compare(a, swapped) == 1
    out = capsys.readouterr().out
    assert "DIFF 'q1'" in out and "'q2'" not in out


def test_compare_writes_and_holds_the_stable_list(tmp_path: Path) -> None:
    a = _csv(
        tmp_path / "a.csv",
        [{"query": "q1", "returned": "k1"}, {"query": "q2", "returned": "k2|k3"}],
    )
    b = _csv(
        tmp_path / "b.csv",
        [{"query": "q1", "returned": "k1"}, {"query": "q2", "returned": "k3|k2"}],
    )
    stable = tmp_path / "stable.json"
    assert ssf.compare(a, b, write_stable=stable) == 0
    assert json.loads(stable.read_text()) == ["q1"]
    # q2 differs but is not listed
    assert ssf.compare(a, b, only_stable=stable) == 0
    c = _csv(
        tmp_path / "c.csv",
        [{"query": "q1", "returned": "k9"}, {"query": "q2", "returned": "k2|k3"}],
    )
    assert ssf.compare(a, c, only_stable=stable) == 1
    missing = _csv(tmp_path / "d.csv", [{"query": "q2", "returned": "k2|k3"}])
    assert ssf.compare(a, missing, only_stable=stable) == 1
    assert ssf.compare(missing, a, only_stable=stable) == 1


def _run(path: Path, ranks: list[str], error: str = "") -> Path:
    rows = [
        {"query": f"q{i}", "hit_rank": r, "reciprocal_rank": f"{1 / int(r):.4f}" if r else "0.0000"}
        for i, r in enumerate(ranks)
    ]
    if error:
        rows[0]["error"] = error
    return _csv(path, rows)


@pytest.mark.parametrize(
    ("head", "metric"),
    [
        (["1", "1", "2", ""], "recall"),  # one miss more
        (["1", "2", "2", "2"], "rank@1"),  # same recall and fewer firsts
        (["1", "1", "3", "3"], "MRR"),  # same recall and rank@1, lower ranks
    ],
)
def test_recall_fails_naming_the_metric_that_fell(
    head: list[str], metric: str, tmp_path: Path, capsys: Any
) -> None:
    base = _run(tmp_path / "base.csv", ["1", "1", "2", "2"])
    assert ssf.recall(base, _run(tmp_path / "head.csv", head)) == 1
    out = capsys.readouterr().out
    assert f"FAIL {metric} fell" in out


def test_recall_passes_when_no_metric_falls_and_fails_on_an_error(tmp_path: Path) -> None:
    base = _run(tmp_path / "base.csv", ["1", "1", "2", "2"])
    assert ssf.recall(base, _run(tmp_path / "same.csv", ["1", "1", "2", "2"])) == 0
    assert ssf.recall(base, _run(tmp_path / "up.csv", ["1", "1", "1", "2"])) == 0
    errored = _run(tmp_path / "err.csv", ["1", "1", "2", "2"], error="503")
    assert ssf.recall(base, errored) == 1
    assert ssf.recall(errored, base) == 1
