"""The check of a document namespace's move to a scan or to clusters
(`server/knowledge/app/vector_method_move.py`), over a copy whose reads find as many of
each sampled vector's exact neighbours as a test says.

A defect these fail on: a move called ready below the recall floor, or failed at it; a
check that reads the copy otherwise than a search of the target will (clusters of a
generation no search routes by, another count of candidates, another multiplier, other
probes, or codes where the scan reads full precision); a failure that is not counted,
audited or named with what keeps serving, or a passed one audited with a stored word
in place of the method that served; a check cut by the pass's
budget that samples again in its next pass, or reads again what it read; a write over
a row a set or another pass wrote while the check read the copy; a row checked that is
not a move still to check, or one left unchecked whose method row clears its override;
one namespace's failure that costs the others their check.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors import codes_state
from server.core.vectors.index import build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import ivf_routers, vector_ivf_build, vector_method_move
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings

ORG, NS, MODEL = "acme", "docs", "m"
STARTED = "2031-03-04 06:00:00.000"
STAMPED = "2031-03-04 07:00:00.000"
KEYS = [(f"doc://{i:02d}", 0, 1) for i in range(40)]
# The candidates a search's copy page asks for at the default page of ten.
PAGE = vi.RECALL_NEIGHBOURS + CANDIDATE_SPARE_KEYS


def _neighbours(i: int, count: int) -> dict[tuple[str, int, int], float]:
    """The exact neighbours of the stored vector `i`: the keys after it, nearer first."""
    return {KEYS[(i + j) % len(KEYS)]: j / 100 for j in range(1, count + 1)}


def _row(key: tuple[str, int, int], distance: float) -> dict[str, Any]:
    return {"source_uri": key[0], "chunk_idx": key[1], "doc_version": key[2], "distance": distance}


class World:
    """The namespace's state row and its copy, behind the calls the check makes."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {"org": ORG, "namespace": NS, "reset": 0}
        self.written: list[tuple[str, dict[str, Any], list[str]]] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        # How many of each vector's ten exact neighbours a read finds.
        self.found = vi.RECALL_NEIGHBOURS
        # The `generation` row's value, and the probes and multiplier it recorded.
        self.generation = ""
        self.recorded = SimpleNamespace(probes=1, codes_multiplier=1)
        self.reads: list[tuple[Any, ...]] = []
        self.samples = 0
        self.scans = 0

    def move(self, target: str, value: str = vi.QUEUED, *, serving: str = vi.HNSW) -> None:
        self.row.update(method=target, build=value, build_age_ms=1000)
        detail = {"method": target, vi.SERVING: serving, vi.STARTED_AT: STARTED}
        self.row["build_detail"] = json.dumps(detail)

    def state(self) -> vi.IndexState:
        return vi.index_state(self.row)

    def detail(self) -> dict[str, Any]:
        return dict(self.state().detail)

    async def build_state(self, spec: Any, org: str, namespace: str, **_: Any) -> vi.IndexState:
        assert (org, namespace) == (ORG, NS)
        return self.state()

    async def write_build(
        self,
        spec: Any,
        org: str,
        ns: str,
        value: str,
        *,
        detail: str,
        keep: Any,
        stamp: Any,
        **_: Any,
    ) -> None:
        held = self.detail()
        written = json.loads(detail)
        kept = {k: held[k] for k in keep if k in held}
        self.row.update(build=value, build_age_ms=0)
        self.row["build_detail"] = json.dumps({**kept, **written, **dict.fromkeys(stamp, STAMPED)})
        self.written.append((value, written, list(stamp)))

    async def read_slots(self, spec: Any, slots: Sequence[str], **_: Any) -> list[dict[str, Any]]:
        assert list(slots) == [methods.GENERATION_SLOT]
        return (
            [{"slot": slots[0], "value": self.generation, "detail": {}}] if self.generation else []
        )

    async def load_generation(self, org: str, ns: str, model: str, value: str) -> Any:
        assert value == self.generation
        return self.recorded

    async def chunk_rows(self, org: str, ns: str, *, model: str, **_: Any) -> int:
        return len(KEYS)

    async def recall_sample(self, org: str, ns: str, *, vectors: int, seed: int, **_: Any) -> Any:
        assert seed == vi.stamp_ms(STARTED)
        self.samples += 1
        return [(key, [float(i)]) for i, key in enumerate(KEYS[:vectors])]

    async def recall_vectors(self, org: str, ns: str, *, keys: Any, **_: Any) -> Any:
        return {k: [float(KEYS.index(k))] for k in keys}

    async def exact_copy_neighbours(
        self, org: str, ns: str, *, vector: Any, count: int, **_: Any
    ) -> Any:
        self.scans += 1
        return _neighbours(int(vector[0]), count)

    def _found(self, vector: Sequence[float]) -> list[dict[str, Any]]:
        i = int(vector[0])
        near = list(_neighbours(i, vi.RECALL_NEIGHBOURS).items())[: self.found]
        far = [_row(KEYS[(i + 20 + j) % len(KEYS)], 1 + j) for j in range(5)]
        return [_row(KEYS[i], 0.0), *(_row(k, d) for k, d in near), *far]

    async def candidates(
        self,
        org: str,
        nss: Any,
        *,
        vector: Any,
        count: int,
        multiplier: Any = None,
        exact: bool = False,
        **kw: Any,
    ) -> list[dict[str, Any]]:
        assert kw.get("cids") is None
        self.reads.append(("whole", count, multiplier, exact))
        return self._found(vector)

    async def read_candidates(
        self, org: str, ns: str, cents: Any, *, vector: Any, probes: int, multiplier: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert cents is self.recorded
        self.reads.append(("clustered", probes, multiplier))
        return self._found(vector)

    async def emit(self, event: str, *, org: str, namespace: str, actor: str, subject: Any) -> str:
        self.audits.append((event, dict(subject)))
        return ""


@pytest.fixture(autouse=True)
def _fresh_codes() -> object:
    codes_state.reset()
    yield
    codes_state.reset()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    for name in ("build_state", "write_build", "read_slots"):
        monkeypatch.setattr(index_state, name, getattr(w, name))
    for name in ("chunk_rows", "recall_sample", "recall_vectors", "exact_copy_neighbours"):
        monkeypatch.setattr(copy_repo, name, getattr(w, name))
    monkeypatch.setattr(copy_repo, "candidates", w.candidates)
    monkeypatch.setattr(vector_ivf_build, "read_candidates", w.read_candidates)
    monkeypatch.setattr(ivf_routers, "load_generation", w.load_generation)
    monkeypatch.setattr(vector_method_move.audit, "emit", w.emit)
    monkeypatch.setattr(
        vector_method_move, "get_embedder", lambda: SimpleNamespace(model_name=MODEL)
    )
    return w


def _never() -> bool:
    return False


async def _turn(w: World, spent: Any = _never) -> str:
    return await vector_method_move.turn(w.state(), model=MODEL, spent=spent)


async def test_a_move_to_exact_is_ready_at_once_without_reading_the_copy(world: World) -> None:
    world.move("exact")

    assert await _turn(world) == vi.READY

    value, detail, stamp = world.written[-1]
    assert (value, detail["method"], detail[vi.SERVING], detail["recall"]) == (
        vi.READY,
        "exact",
        "exact",
        1.0,
    )
    assert stamp == [vi.READY_AT] and world.samples == 0 and world.reads == []
    assert world.state().move() == vi.Move("exact", "exact")
    assert world.audits == [
        (
            build.METHOD_SERVING_EVENT,
            {"index": "chunk_vectors", "method": "exact", "recall": 1.0, "moved_from": "hnsw"},
        )
    ]


@pytest.mark.parametrize(("found", "passed"), [(10, True), (9, False)])
async def test_a_move_to_codes_first_serves_only_at_the_recall_floor(
    world: World, found: int, passed: bool
) -> None:
    """The codes-first copy page a search reads, its candidates at the deployment's
    multiplier, against the exact neighbours of the sampled vectors: at the floor the target serves; below
    it the move fails, counted under the copy, audited with what keeps serving, and the
    method it moves from keeps serving."""
    world.move("codes_first")
    world.found = found
    failures = build.failed_builds().get(
        (vector_ivf_build.COPY_TABLE_NAME, vi.RECALL_CHECK_FAILED), 0
    )

    outcome = await _turn(world)

    assert world.reads and set(world.reads) == {("whole", PAGE, None, False)}
    assert world.samples == 1 and world.scans == vi.RECALL_SAMPLE_VECTORS
    value, detail, _stamp = world.written[-1]
    assert vector_ivf_build.RECALL_REFERENCE not in detail
    counted = build.failed_builds().get(
        (vector_ivf_build.COPY_TABLE_NAME, vi.RECALL_CHECK_FAILED), 0
    )
    if passed:
        assert (outcome, value, detail[vi.SERVING], detail["recall"]) == (
            vi.READY,
            vi.READY,
            "codes_first",
            1.0,
        )
        assert counted == failures
        return
    assert (outcome, value, detail[vi.SERVING], detail["recall"]) == (
        vi.FAILED,
        vi.FAILED,
        vi.HNSW,
        0.9,
    )
    assert detail["reason"] == vi.RECALL_CHECK_FAILED and counted == failures + 1
    assert world.state().move() == vi.Move("codes_first", vi.HNSW)
    assert world.audits == [
        (
            build.BUILD_FAILED_EVENT,
            {
                "index": "chunk_vectors",
                "method": "codes_first",
                "reason": vi.RECALL_CHECK_FAILED,
                "recall": 0.9,
                "serving": "hnsw",
            },
        )
    ]


@pytest.mark.parametrize(
    ("found", "outcome", "key"), [(5, vi.FAILED, "serving"), (10, vi.READY, "moved_from")]
)
async def test_a_move_from_the_scan_names_the_class_scan_in_its_audit(
    world: World, found: int, outcome: str, key: str
) -> None:
    """Failed or passed, the audit of a move from the scan names the class's scan, as
    the status does, never the stored word."""
    world.move("codes_first", serving=vi.BRUTE_FORCE)
    world.found = found
    assert await _turn(world) == outcome
    assert world.audits[-1][1][key] == methods.class_scan("documents")


async def test_a_move_to_clusters_is_read_as_its_searches_will_read_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the clusters of the generation the `generation` row names, at its recorded
    probes and multiplier where they pass the settings'; with no generation, the whole
    copy as one cluster at the settings' multiplier, both at the default page's
    candidates. A cleared override whose class default is `ivf` routes by no cluster:
    its searches take the copy page of the class's scan, codes first at the deployment's
    multiplier, or at full precision where that scan is `exact`."""
    monkeypatch.setattr(settings, "vector_ivf_probes", 4)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 3)
    world.recorded = SimpleNamespace(probes=9, codes_multiplier=2)
    world.generation = methods.generation_value(5, "t")
    world.move(vi.IVF, serving="exact")

    assert await _turn(world) == vi.READY
    assert set(world.reads) == {("clustered", 9, 3)}

    world.reads.clear()
    world.generation = ""
    world.move(vi.IVF, serving="exact")
    assert await _turn(world) == vi.READY
    assert set(world.reads) == {("whole", vi.CANDIDATE_COUNT, 3, False)}

    monkeypatch.setattr(settings, "vector_method_default_documents", vi.IVF)
    for scan, exact in (("codes_first", False), ("exact", True)):
        monkeypatch.setattr(methods, "class_scan", lambda cls, scan=scan: scan)
        world.reads.clear()
        world.generation = methods.generation_value(5, "t")
        world.move(vi.IVF, serving="exact")
        world.row["method"] = vi.DEFAULT
        assert await _turn(world) == vi.READY
        assert set(world.reads) == {("whole", PAGE, None, exact)}


async def test_a_check_cut_by_the_budget_goes_on_with_its_sample(world: World) -> None:
    world.move("codes_first")
    calls = iter(range(100))

    def cut() -> bool:
        return next(calls) >= 3

    assert await _turn(world, cut) == vi.VERIFYING
    value, detail, stamp = world.written[-1]
    kept = detail[vector_ivf_build.RECALL_REFERENCE]
    assert (value, stamp, len(kept["keys"])) == (vi.VERIFYING, [], vi.RECALL_SAMPLE_VECTORS)
    assert 0 < len(kept["exact"]) < vi.RECALL_SAMPLE_VECTORS and world.reads == []
    assert world.state().detail[vi.STARTED_AT] == STARTED

    assert await _turn(world) == vi.READY
    assert world.samples == 1 and world.scans == vi.RECALL_SAMPLE_VECTORS


async def test_a_check_cut_between_two_reads_goes_on_from_the_reads_it_kept(
    world: World,
) -> None:
    """The budget is checked between two reads of the sample too: a check cut there is
    written `verifying` with the reads so far, and the next pass reads the rest of the
    sample alone, its recall counting every read once."""
    world.move("codes_first")
    world.found = 9

    def cut() -> bool:
        return len(world.reads) >= 5

    assert await _turn(world, cut) == vi.VERIFYING
    value, detail, _stamp = world.written[-1]
    assert value == vi.VERIFYING and len(world.reads) == 5
    assert detail[vector_method_move.READS] == {
        "of": vector_method_move.COPY_PAGE,
        "done": 5,
        "hits": 45,
        "wanted": 50,
    }

    assert await _turn(world) == vi.FAILED
    assert len(world.reads) == vi.RECALL_SAMPLE_VECTORS
    assert world.samples == 1 and world.scans == vi.RECALL_SAMPLE_VECTORS
    value, detail, _stamp = world.written[-1]
    assert (value, detail["recall"]) == (vi.FAILED, 0.9)
    assert vector_method_move.READS not in detail
    assert vector_ivf_build.RECALL_REFERENCE not in detail


@pytest.mark.parametrize("set_meanwhile", ["other_method", "begun_again", "unserved"])
async def test_a_row_written_while_the_check_reads_the_copy_is_not_written_over(
    world: World, monkeypatch: pytest.MonkeyPatch, set_meanwhile: str
) -> None:
    """The check reads the row again before its write: a set to another method, the same
    move begun again, or the graph turned from searches while it read the copy stands,
    and the check writes and audits nothing."""
    world.move("codes_first")
    read = world.candidates

    async def candidates(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        if not world.reads:
            match set_meanwhile:
                case "other_method":
                    world.move(vi.IVF, serving="exact")
                case "begun_again":
                    held = world.detail() | {vi.STARTED_AT: STAMPED}
                    world.row["build_detail"] = json.dumps(held)
                case "unserved":
                    world.move("codes_first", serving=vi.BRUTE_FORCE)
        return await read(*args, **kw)

    monkeypatch.setattr(copy_repo, "candidates", candidates)

    assert await _turn(world) == "waiting"
    assert world.written == [] and world.audits == []


@pytest.mark.parametrize(
    "case", ["ready", "failed", "graph", "same", "other_method", "reset_pending", "spent"]
)
async def test_only_a_move_still_to_check_is_checked(world: World, case: str) -> None:
    world.move("codes_first")
    match case:
        case "ready" | "failed":
            world.move("codes_first", case)
        case "graph":
            world.row["build_detail"] = json.dumps({"method": vi.HNSW, vi.SERVING: "exact"})
        case "same":
            world.move("codes_first", serving="codes_first")
        case "other_method":
            world.row["method"] = "exact"
        case "reset_pending":
            world.row["reset_pending"] = 1

    outcome = await _turn(world, (lambda: True) if case == "spent" else _never)

    assert outcome == "waiting" and world.written == [] and world.samples == 0


async def test_a_pass_checks_each_move_of_an_org_that_takes_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One namespace's failure costs the others nothing; an org that takes no work, or
    a row that is no move to check, is not turned."""
    world.move("exact")
    moving = world.state()
    states = [
        moving,
        moving._replace(namespace="broken"),
        moving._replace(org="refused"),
        moving._replace(namespace="plain", method="exact", build=vi.OFF, detail={}),
    ]
    turned: list[str] = []
    real = vector_method_move.turn

    async def turn(state: vi.IndexState, **kw: Any) -> str:
        turned.append(f"{state.org}/{state.namespace}")
        if state.namespace == "broken":
            raise RuntimeError("down")
        return await real(state, **kw)

    monkeypatch.setattr(vector_method_move, "turn", turn)
    after = build.AfterPass(states, time.monotonic(), ["refused"], lambda: None)  # type: ignore[arg-type]

    outcome = await vector_method_move.run_once(after)

    assert outcome == {"move.ready": 1, "move.errors": 1}
    assert turned == [f"{ORG}/{NS}", f"{ORG}/broken"]
