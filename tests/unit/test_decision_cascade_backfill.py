"""The lineage worker's backfill (`server.memory.app.decision_cascade`): the edge each
standing extractor row without one gets, the round-robin cursor, guarded discovery and
the write-mark gate, over fakes of the store, the leases and the clock. The cascade runs
beside it over no candidate (tests/unit/test_decision_cascade_legs.py covers it)."""

from __future__ import annotations

import asyncio
import json
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases, namespace_write_marks, org_registry
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_review
from server.memory.domain.lineage import LineageEdge, citation_prefix
from server.memory.store import decision_reviews, decision_sources
from server.settings import settings
from server.workers import pass_context
from server.workers.status import PUBLIC_COUNTS

AGENT = "loom-decisions"
NOW = 1_800_000_000.0


class _Clock:
    def __init__(self) -> None:
        self.mono = 0.0
        self.wall = NOW

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def time_ns(self) -> int:
        return int(self.wall * 1_000_000_000)


def _row(key: str, uri: str, **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="o",
        namespace="ns",
        agent=AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=f"id-{key}",
        version=5,
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha",
        value="Decided.",
        tags=["decision"],
        source_resource_id=f"knowledge:docs/{uri}#Intro",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _head(deleted: bool = False, user_id: str = "-", **md: Any) -> HeadFacts:
    return HeadFacts(1, deleted, None, user_id, "d", 1, md, ("source:drive",))


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = _Clock()
        self.rows: dict[str, SimpleNamespace] = {}
        self.heads: dict[tuple[str, str], HeadFacts] = {}
        self.edges: dict[tuple[Any, ...], LineageEdge] = {}  # by sort key
        self.authors: dict[str, str] = {}
        self.author_pairs: list[list[tuple[str, str]]] = []
        self.writes: list[LineageEdge] = []
        self.rewrites: list[tuple[LineageEdge, int]] = []
        self.write_versions: list[int | None] = []
        self.edge_namespaces: list[tuple[str, str]] = []  # each citing "docs"
        self.candidate_reads: list[tuple[str, str]] = []
        self.prints: dict[str, tuple[int, int]] = {}  # doc namespace -> fingerprint
        self.discovered: list[tuple[str, str]] | Exception = []
        self.discoveries = 0
        self.unbacked_calls: list[tuple[str, str, str]] = []
        self.leases: list[str] = []
        self.marks: dict[str, dict[str, datetime]] = {}
        self.mark_reads: list[str] = []
        self.refused: list[str] | None = []
        self.deadline = 100.0
        self.reviewed_orgs: list[str] | Exception = []
        self.review_legs: list[str] = []
        self.leg_answers: dict[str, Any] = {}
        self.leg_cost = 0.0

        async def edge_namespaces(*, refused: Any, ch: Any = None) -> Any:
            return [(org, ns, ("docs",)) for org, ns in self.edge_namespaces]

        async def document_fingerprints(org: str, namespaces: Any, **kw: Any) -> Any:
            return {d: self.prints.get(d, (1, 1)) for d in namespaces}

        async def candidates(org: str, ns: str, doc_nss: Any, limit: int, **kw: Any) -> Any:
            self.candidate_reads.append((org, ns))
            return []

        async def extractor_namespaces(*, refused: Any, ch: Any = None) -> Any:
            self.discoveries += 1
            if isinstance(self.discovered, Exception):
                raise self.discovered
            return list(self.discovered)

        async def unbacked_keys(
            org: str, ns: str, limit: int, *, after: str = "", doc: Any = None, ch=None
        ):
            self.unbacked_calls.append((org, ns, after))
            cited = "knowledge:" if doc is None else citation_prefix(*doc)
            # the keys whose row has a non-deleted edge naming its own id (at `doc`, given)
            backed = {
                e.key[4]
                for e in self.edges.values()
                if e.state != "deleted"
                and doc in (None, e.address)
                and self.rows.get(e.key[4]) is not None
                and self.rows[e.key[4]].memory_id == e.memory_id
            }
            keys = sorted(
                k
                for k, row in self.rows.items()
                if k > after and k not in backed and row.source_resource_id.startswith(cited)
            )
            return keys[:limit]

        async def by_identity(keys: Any, **kw: Any) -> Any:
            return {k: self.rows[k[5]] for k in keys if k[5] in self.rows}

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            out: dict[Any, list[LineageEdge]] = {}
            for e in self.edges.values():
                if e.key in keys:
                    out.setdefault(e.key, []).append(e)
            return out

        async def content_authors(org: str, ns: str, pairs: Any, **kw: Any) -> Any:
            self.author_pairs.append(list(pairs))
            return {k: self.authors[k] for k, _ in pairs if k in self.authors}

        async def write_edges(edges: Any, **kw: Any) -> None:
            self.write_versions.append(kw.get("version"))
            for e in edges:
                self.writes.append(e)
                self.edges[(*e.key, e.doc_namespace, e.source_uri)] = e

        async def rewrite_edges(pairs: Any, **kw: Any) -> list[LineageEdge]:
            for edge, over in pairs:
                self.rewrites.append((edge, over))
                self.edges[(*edge.key, edge.doc_namespace, edge.source_uri)] = edge
            return []

        async def head_facts(org: str, ns: str, uris: Any) -> Any:
            return {u: self.heads[(ns, u)] for u in uris if (ns, u) in self.heads}

        @asynccontextmanager
        async def lease(name: str, *, ttl_s: float, **kw: Any) -> Any:
            self.leases.append(name)
            yield None

        async def last_writes(org: str, namespaces: list[str], **kw: Any) -> Any:
            self.mark_reads.append(org)
            return dict(self.marks.get(org, {}))

        async def work_refused() -> Any:
            return self.refused

        async def reviewed_orgs(*, refused: Any, ch: Any = None) -> Any:
            if isinstance(self.reviewed_orgs, Exception):
                raise self.reviewed_orgs
            return [o for o in self.reviewed_orgs if o not in refused]

        async def review_records_leg(org: str, refused: Any, *, stop_at: float) -> Any:
            self.review_legs.append(org)
            got = self.leg_answers.get(org, decision_review.LegCounts())
            if isinstance(got, Exception):
                raise got
            self.clock.mono += self.leg_cost
            return got

        for name, fake in (
            ("edge_namespaces", edge_namespaces),
            ("document_fingerprints", document_fingerprints),
            ("candidates", candidates),
            ("extractor_namespaces", extractor_namespaces),
            ("unbacked_keys", unbacked_keys),
            ("edges_of_decisions", edges_of_decisions),
            ("content_authors", content_authors),
            ("write_edges", write_edges),
            ("rewrite_edges", rewrite_edges),
        ):
            monkeypatch.setattr(decision_sources, name, fake)
        monkeypatch.setattr(dc, "memory_rows_by_identity_keys", by_identity)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(leases, "cluster_lease", lease)
        monkeypatch.setattr(namespace_write_marks, "last_writes", last_writes)
        monkeypatch.setattr(org_registry, "work_refused", work_refused)
        monkeypatch.setattr(decision_reviews, "reviewed_orgs", reviewed_orgs)
        monkeypatch.setattr(decision_review, "review_records_leg", review_records_leg)
        monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: refused is not None)
        monkeypatch.setattr(dc, "time", self.clock)
        monkeypatch.setattr(dc, "_SEEN", OrderedDict())
        monkeypatch.setattr(dc, "_DISCOVERED", set())
        monkeypatch.setattr(dc, "_discovered_here", False)
        monkeypatch.setattr(
            "server.workers.registry.pass_deadline_seconds", lambda worker: self.deadline
        )

    def add(self, key: str, uri: str, **over: Any) -> SimpleNamespace:
        self.rows[key] = _row(key, uri, **over)
        return self.rows[key]

    def edge(self, row: Any, uri: str, **over: Any) -> LineageEdge:
        base: dict[str, Any] = dict(
            org="o",
            key=(row.namespace, AGENT, "-", "-", row.memory_key),
            doc_namespace="docs",
            source_uri=uri,
            memory_id=row.memory_id,
            section="Intro",
            doc_revision=1,
            origin="document",
            item_type="other_document",
            item_time=None,
            quotes=(),
            outcome_quote_sha256="",
            check_flags=(),
            state="live",
            cause="",
            kept_by="",
            pass_id="",
            version=3,
        )
        base.update(over)
        e = LineageEdge(**base)
        self.edges[(*e.key, e.doc_namespace, e.source_uri)] = e
        return e

    async def run(self, cursor: str = "") -> tuple[dict[str, Any], Any]:
        ctx = pass_context.begin(dc.WORKER, resume_cursor=cursor)
        try:
            out = await dc.run()
        finally:
            pass_context.clear()
        return out, ctx


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _by_key(edges: list[LineageEdge]) -> dict[str, LineageEdge]:
    return {e.key[4]: e for e in edges}


async def test_the_backfill_writes_each_rows_edge(world: _World) -> None:
    world.add("live", "live.md")
    world.add("pinned", "gone.md", pinned=True)
    world.add("unpinned", "gone2.md")
    world.add("nohead", "never.md")
    world.heads[("docs", "live.md")] = _head(user_id="u", ingested_format="transcript")
    world.heads[("docs", "gone.md")] = _head(deleted=True)
    world.heads[("docs", "gone2.md")] = _head(deleted=True)
    world.authors = {k: "worker:knowledge-source-sync" for k in world.rows}
    done = await dc.backfill_namespace("o", "ns")
    assert done == dc.Backfill(read=4, written=4, after="unpinned")
    got = _by_key(world.writes)
    assert (got["live"].state, got["live"].cause, got["live"].doc_user_id) == ("live", "", "u")
    assert got["live"].origin == "meeting" and got["live"].source_name == "drive"
    assert (got["pinned"].state, got["pinned"].kept_by, got["pinned"].cause) == (
        "kept",
        "pinned",
        "unknown",
    )
    assert (got["unpinned"].state, got["unpinned"].cause) == ("live", "")
    # a citation of an address no document row ever held
    assert (got["nohead"].state, got["nohead"].doc_user_id) == ("live", "")
    assert all(e.judged_version == 0 and e.quotes == () for e in world.writes)
    assert all(e.section == "Intro" for e in world.writes)


async def test_a_new_edge_is_written_at_the_time_its_absence_was_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the backfill writes a new edge above an edge the extractor wrote, with its
    quotes, after the backfill read that the key had none."""
    world.add("k", "a.md")
    world.heads[("docs", "a.md")] = _head()
    read = world.clock.time_ns()
    real = decision_sources.edges_of_decisions

    async def later(org: str, keys: Any, **kw: Any) -> Any:
        out = await real(org, keys, **kw)
        world.clock.wall += 5  # the reads after it take five seconds
        return out

    monkeypatch.setattr(decision_sources, "edges_of_decisions", later)
    await dc.backfill_namespace("o", "ns")
    assert world.write_versions == [read]


async def test_the_stored_edges_are_read_sequentially(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the backfill reads the keys' stored edges without sequential consistency:
    a replica that has not seen the edge the extractor just wrote, with its quotes, would
    answer none, and the backfill would write a quote-less edge above it."""
    from server.core.ch import sequential_reads_active

    world.add("k", "a.md")
    world.heads[("docs", "a.md")] = _head()
    real = decision_sources.edges_of_decisions
    sequential: list[bool] = []

    async def read(org: str, keys: Any, **kw: Any) -> Any:
        sequential.append(sequential_reads_active())
        return await real(org, keys, **kw)

    monkeypatch.setattr(decision_sources, "edges_of_decisions", read)
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md"), dry_run=True) == 1
    await dc.backfill_namespace("o", "ns")
    assert sequential == [True, True] and len(world.writes) == 1


async def test_a_documents_rows_are_backfilled_alone(world: _World) -> None:
    """Fails when the extractor's backfill of one document writes the edge of a row citing
    another, or leaves one of the document's rows without its edge."""
    world.add("mine", "a.md")
    world.add("heading", "a.md", source_resource_id="knowledge:docs/a.md#C# bindings")
    world.add("other", "b.md")
    world.heads[("docs", "a.md")] = _head()
    world.heads[("docs", "b.md")] = _head()
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md")) == 2
    assert sorted(e.key[4] for e in world.writes) == ["heading", "mine"]
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md")) == 0


async def test_a_row_whose_own_edge_is_at_another_document_gets_one_at_this_one(
    world: _World,
) -> None:
    """Fails when the backfill of one document reads every edge of the namespace: a row
    revised from the document whose edge write there failed keeps only its own edge at
    the document it was mined from before, and the document's run reads it as another
    writer's."""
    earlier = world.edge(world.add("k", "a.md"), "b.md")
    world.heads[("docs", "a.md")] = _head()
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md"), dry_run=True) == 1
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md")) == 1
    (edge,) = world.writes
    assert (edge.key[4], edge.source_uri, edge.memory_id) == ("k", "a.md", "id-k")
    assert world.rewrites == [] and earlier in world.edges.values()
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md")) == 0


async def test_a_row_citing_a_longer_address_is_not_the_documents(world: _World) -> None:
    """Fails when the backfill of one document counts or writes the edge of a row whose
    citation starts with its address but names a longer one that exists: a dry run would
    stop, and a run in another namespace refuse, for a row that is not the document's."""
    world.add("v2", "a.md", source_resource_id="knowledge:docs/a.md#v2#Intro")
    world.heads[("docs", "a.md")] = _head()
    world.heads[("docs", "a.md#v2")] = _head()
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md"), dry_run=True) == 0
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md")) == 0
    assert world.writes == []
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md#v2")) == 1


async def test_a_dry_backfill_counts_the_edges_it_would_write_and_writes_none(
    world: _World,
) -> None:
    """Fails when a dry run's backfill writes, or counts a row whose address holds an
    earlier incarnation's refused edge, which no run ever replaces."""
    world.add("new", "a.md")
    old = world.add("refused", "a.md", memory_id="m2")
    world.edge(old, "a.md", memory_id="m1", state="refused", cause="deleted")
    world.add("retired", "a.md", memory_id="m4")
    world.edge(world.rows["retired"], "a.md", memory_id="m3", state="retired", cause="deleted")
    world.heads[("docs", "a.md")] = _head()
    assert await dc.backfill_cited("o", "ns", ("docs", "a.md"), dry_run=True) == 2
    assert world.writes == [] and world.rewrites == []


async def test_a_hash_in_a_heading_resolves_to_the_document_that_exists(world: _World) -> None:
    world.add("k", "doc", source_resource_id="knowledge:docs/doc#v2#Intro")
    world.heads[("docs", "doc")] = _head()
    await dc.backfill_namespace("o", "ns")
    (edge,) = world.writes
    assert (edge.source_uri, edge.section) == ("doc", "v2#Intro")


async def test_a_row_mined_again_after_a_purge_gets_its_own_edge(world: _World) -> None:
    row = world.add("k", "a.md")
    world.heads[("docs", "a.md")] = _head()
    world.edge(row, "", memory_id="id-old", state="deleted", cause="retention")
    await dc.backfill_namespace("o", "ns")
    (edge,) = world.writes
    assert (edge.source_uri, edge.memory_id, edge.state) == ("a.md", "id-k", "live")


async def test_re_mined_by_an_older_build_at_another_address(world: _World) -> None:
    row = world.add("k", "b.md", memory_id="m2")
    world.heads[("docs", "b.md")] = _head()
    earlier = world.edge(row, "a.md", memory_id="m1", state="retired", cause="deleted")
    await dc.backfill_namespace("o", "ns")
    (edge,) = world.writes
    assert (edge.source_uri, edge.memory_id, edge.state) == ("b.md", "m2", "live")
    assert world.rewrites == [] and world.edges[(*earlier.key, "docs", "a.md")] == earlier
    world.writes.clear()
    assert await dc.backfill_namespace("o", "ns") == dc.Backfill(0, 0, "")


@pytest.mark.parametrize("state", ["retired", "refused"])
async def test_re_mined_by_an_older_build_at_the_same_address(world: _World, state: str) -> None:
    row = world.add("k", "a.md", memory_id="m2")
    world.heads[("docs", "a.md")] = _head()
    world.edge(row, "a.md", memory_id="m1", state=state, cause="deleted", version=11)
    await dc.backfill_namespace("o", "ns")
    assert world.writes == []
    if state == "retired":
        ((edge, over),) = world.rewrites
        assert over == 11 and (edge.memory_id, edge.state) == ("m2", "live")
    else:
        assert world.rewrites == []
        assert await dc.backfill_namespace("o", "ns") == dc.Backfill(1, 0, "k")


async def test_a_row_whose_author_is_not_read_gets_no_edge(world: _World) -> None:
    world.add("k", "gone.md")
    world.heads[("docs", "gone.md")] = _head(deleted=True)
    assert await dc.backfill_namespace("o", "ns") == dc.Backfill(1, 0, "k")
    assert world.writes == []


async def test_a_standing_row_that_is_not_served_stays_live(world: _World) -> None:
    world.add("superseded", "gone.md", status="superseded")
    world.add("duplicate", "gone.md", status="duplicate")
    world.heads[("docs", "gone.md")] = _head(deleted=True)
    await dc.backfill_namespace("o", "ns")
    assert sorted((e.key[4], e.state, e.judged_version) for e in world.writes) == [
        ("duplicate", "live", 0),
        ("superseded", "live", 0),
    ]
    assert all(pairs == [] for pairs in world.author_pairs)


async def test_two_backfills_at_once_write_one_value_per_key(world: _World) -> None:
    for i in range(3):
        world.add(f"k{i}", "a.md")
    world.heads[("docs", "a.md")] = _head()
    await asyncio.gather(dc.backfill_namespace("o", "ns"), dc.backfill_namespace("o", "ns"))
    values = {(e.key[4], e.state, e.memory_id, e.source_uri) for e in world.writes}
    assert len(values) == 3


async def test_a_pass_runs_inside_its_record_and_declares_public_counts(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert dc.PUBLIC == PUBLIC_COUNTS["decision_cascade"]
    recorded: list[str] = []
    real = dc.record_pass

    def spy(name: str, **kw: Any) -> Any:
        recorded.append(name)
        return real(name, **kw)

    monkeypatch.setattr(dc, "record_pass", spy)
    world.edge_namespaces = [("o", "ns")]
    world.add("k", "a.md")
    world.heads[("docs", "a.md")] = _head()
    out, ctx = await world.run()
    assert recorded == ["decision_cascade"]
    assert out == {"backfilled": 1, "namespaces": 1}
    assert ctx.public_counts == {"backfilled": 1, "namespaces": 1}
    world.refused = None
    out, ctx = await world.run()
    assert out == {"idle": "cell_gate"} and ctx.idle


async def test_the_namespaces_are_taken_round_robin_from_the_cursor(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.edge_namespaces = [("o", n) for n in ("a", "b", "c")]
    swept: list[str] = []

    async def slow(org: str, ns: str, doc_nss: Any, counts: Any, refused: Any, **kw: Any) -> None:
        swept.append(ns)
        world.clock.mono += 0.9 * world.deadline

    monkeypatch.setattr(dc, "sweep_namespace", slow)
    cursor = ""
    for n, ns in enumerate(("a", "b", "c")):
        _out, ctx = await world.run(cursor)
        assert swept[n] == ns and ctx.behind
        cursor = ctx.cursor
        assert json.loads(cursor)["after"] == ["o", ns]
        world.clock.mono = 0.0

    async def fast(org: str, ns: str, doc_nss: Any, counts: Any, refused: Any, **kw: Any) -> None:
        swept.append(ns)

    monkeypatch.setattr(dc, "sweep_namespace", fast)
    _out, ctx = await world.run(cursor)
    assert swept[3:] == ["a", "b", "c"] and "after" not in json.loads(ctx.cursor)


async def test_a_failed_discovery_keeps_the_namespaces_found_before(world: _World) -> None:
    world.discovered = [("o", "n1")]
    _out, ctx = await world.run()
    first = json.loads(ctx.cursor)
    assert first["discovered_at"] == int(NOW) and "retry_at" not in first
    world.discovered = RuntimeError("discovery down")
    world.clock.wall += dc.DISCOVERY_EVERY.total_seconds()
    _out, ctx = await world.run(ctx.cursor)
    cursor = json.loads(ctx.cursor)
    assert [what for what, _cls, _msg in ctx.failures] == ["discovery"]
    assert cursor["discovered_at"] == int(NOW)
    assert cursor["retry_at"] == int(world.clock.wall + dc.DISCOVERY_RETRY.total_seconds())
    assert ("o", "n1") in dc._DISCOVERED and world.unbacked_calls[-1][:2] == ("o", "n1")
    tries = world.discoveries
    world.clock.wall += 60
    _out, ctx = await world.run(ctx.cursor)
    assert world.discoveries == tries  # not before retry_at
    world.discovered = [("o", "n2")]
    world.clock.wall += dc.DISCOVERY_RETRY.total_seconds()
    _out, ctx = await world.run(ctx.cursor)
    cursor = json.loads(ctx.cursor)
    assert dc._DISCOVERED == {("o", "n2")} and "retry_at" not in cursor


async def test_a_process_discovers_at_its_first_pass(world: _World) -> None:
    cursor = json.dumps({"discovered_at": int(NOW - 3600)})
    await world.run(cursor)
    assert world.discoveries == 1
    await world.run(cursor)
    assert world.discoveries == 1


async def test_the_backfill_runs_only_when_due(world: _World) -> None:
    world.edge_namespaces = [("o", "ns")]
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    world.marks = {"o": {"ns": t0}}
    await world.run()
    assert len(world.unbacked_calls) == 1 and len(world.leases) == 1
    await world.run()  # same mark
    assert len(world.unbacked_calls) == 1 and len(world.leases) == 1
    world.marks = {"o": {"ns": t0 + timedelta(seconds=1)}}
    await world.run()  # a later mark
    assert len(world.unbacked_calls) == 2
    world.marks = {"o": {"ns": t0 + timedelta(seconds=1), "*": t0 + timedelta(hours=1)}}
    await world.run()  # only the org-wide mark moved
    assert len(world.unbacked_calls) == 3
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()  # forced
    assert len(world.unbacked_calls) == 4


async def test_the_cascade_sweeps_when_its_documents_or_mark_move(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.edge_namespaces = [("o", "ns")]
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    world.marks = {"o": {"ns": t0}}
    await world.run()
    assert world.candidate_reads == [("o", "ns")]
    await world.run()  # nothing moved
    assert len(world.candidate_reads) == 1
    world.prints["docs"] = (2, 1)  # a document of the cited namespace was written
    await world.run()
    assert len(world.candidate_reads) == 2
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()  # forced
    assert len(world.candidate_reads) == 3
    monkeypatch.setattr(settings, "decision_cascade_enabled", False)
    world.prints["docs"] = (3, 1)
    world.marks = {"o": {"ns": t0 + timedelta(seconds=1)}}
    await world.run()  # the backfill still runs
    assert len(world.candidate_reads) == 3 and len(world.unbacked_calls) == 3


async def test_a_backfill_cut_at_its_bound_continues_next_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc, "ROWS_PER_NAMESPACE", 2)
    monkeypatch.setattr(dc, "BACKFILL_BATCH", 2)
    world.edge_namespaces = [("o", "ns")]
    world.authors = {}
    for k in ("a", "b", "c"):
        world.add(k, "gone.md")  # unknown authors: never backed, always answered
    world.heads[("docs", "gone.md")] = _head(deleted=True)
    await world.run()
    await world.run()
    assert [after for _o, _n, after in world.unbacked_calls] == ["", "b"]


async def test_the_write_marks_are_read_once_per_org(world: _World) -> None:
    world.edge_namespaces = [("o1", "a"), ("o1", "b"), ("o2", "a")]
    await world.run()
    assert world.mark_reads == ["o1", "o2"]


def test_the_store_reads_no_write_mark_itself() -> None:
    source = Path(decision_sources.__file__).read_text()
    assert "namespace_write_marks" not in source


async def test_a_namespace_another_holder_keeps_is_left(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def busy(name: str, **kw: Any) -> Any:
        raise leases.LeaseBusy(name)
        yield None

    monkeypatch.setattr(leases, "cluster_lease", busy)
    counts: Counter[str] = Counter()
    await dc.sweep_namespace("o", "ns", ("docs",), counts, [])
    assert counts == Counter() and world.unbacked_calls == []
    assert ("o", "ns") not in dc._SEEN


# The review leg (server.memory.app.decision_review.review_records_leg) runs per org
# before the ring: every org with mined decisions or with review records.


async def test_the_review_leg_visits_the_rings_orgs_and_the_orgs_with_records(
    world: _World,
) -> None:
    world.edge_namespaces = [("o", "ns")]
    world.reviewed_orgs = ["r", "o"]  # r holds recorded decisions only
    world.leg_answers["r"] = decision_review.LegCounts(reconciled=2, backfilled=3)
    out, ctx = await world.run()
    assert world.review_legs == ["o", "r"]
    assert out["review_records_backfilled"] == 3 and out["review_records_reconciled"] == 2
    # Only the backfill count is public; a full loop drops the review cursor.
    assert ctx.public_counts["review_records_backfilled"] == 3
    assert "review_records_reconciled" not in ctx.public_counts
    assert "review_after" not in json.loads(ctx.cursor)


async def test_a_refused_org_takes_no_review_leg(world: _World) -> None:
    world.reviewed_orgs = ["a", "b"]
    world.refused = ["a"]
    await world.run()
    assert world.review_legs == ["b"]


async def test_one_orgs_failed_review_leg_does_not_stop_the_next(world: _World) -> None:
    world.reviewed_orgs = ["a", "b"]
    world.leg_answers["a"] = RuntimeError("boom")
    _out, ctx = await world.run()
    assert world.review_legs == ["a", "b"]
    assert [f[0] for f in ctx.failures] == ["review_leg"]


async def test_an_unread_list_of_reviewed_orgs_leaves_the_ring_running(world: _World) -> None:
    world.edge_namespaces = [("o", "ns")]
    world.reviewed_orgs = RuntimeError("decision_reviews unreachable")
    out, ctx = await world.run()
    assert world.review_legs == ["o"]
    assert [f[0] for f in ctx.failures] == ["review_leg"]
    assert out["namespaces"] == 1


async def test_the_review_leg_resumes_round_robin_from_its_cursor(world: _World) -> None:
    world.reviewed_orgs = ["a", "b", "c"]
    # Each org's leg spends a fifth of the pass: two fit in the review share (0.3).
    world.leg_cost = 0.2 * world.deadline
    _out, ctx = await world.run()
    assert world.review_legs == ["a", "b"]
    assert json.loads(ctx.cursor)["review_after"] == "b"
    world.review_legs.clear()
    _out, ctx = await world.run(ctx.cursor)
    assert world.review_legs == ["c", "a"]
    assert json.loads(ctx.cursor)["review_after"] == "a"


@pytest.mark.parametrize(("review_cost", "stop_at"), [(10.0, 30.0), (30.0, 50.0)])
async def test_the_maker_backfill_runs_after_the_review_leg_for_a_fifth_of_the_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch, review_cost: float, stop_at: float
) -> None:
    """Fails when the pass does not run the decision maker backfill after its review leg,
    gives it more than a fifth of its deadline or time past half of it, or loses the
    records it rewrote from its outcome or its place from the stored cursor."""
    from server.memory.app import decision_backfill, decision_gates
    from server.memory.store import records

    turns: list[tuple[str, Any, float]] = []

    async def ready() -> bool:
        return True

    async def next_maker_org(value: str, *, after: str, refused: Any, ch: Any = None) -> Any:
        return "o" if after < "o" else None

    async def turn(org: str, cursor: Any, *, stop_at: float) -> decision_backfill.Turn:
        turns.append((org, cursor, stop_at))
        return decision_backfill.Turn(("ns", "00000000-0000-0000-0000-000000000007"), 4, True)

    monkeypatch.setattr(decision_gates, "maker_backfill_ready", ready)
    monkeypatch.setattr(records, "next_maker_org", next_maker_org)
    monkeypatch.setattr(decision_backfill, "maker_backfill_turn", turn)
    monkeypatch.setattr(decision_backfill, "time", world.clock)
    world.reviewed_orgs = ["o"]
    world.leg_cost = review_cost  # of a 100-second deadline
    out, ctx = await world.run()
    assert world.review_legs == ["o"]
    assert turns == [("o", decision_backfill.START, stop_at)]
    assert out["makers_emptied"] == 4
    assert json.loads(ctx.cursor)["maker"] == {
        "org": "o",
        "after": ["ns", "00000000-0000-0000-0000-000000000007"],
    }


class _Sweeps:
    """`cascade_namespace` answering a set result per namespace, and the lag gauges as
    published."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.results: dict[str, dc.SweepResult] = {}
        self.gauges: dict[str, float] = {}

        async def cascade(org: str, ns: str, doc_nss: Any, counts: Any) -> dc.SweepResult:
            return self.results.get(ns, dc.SweepResult())

        def gauge(name: str, seconds: float) -> None:
            self.gauges[name] = seconds

        monkeypatch.setattr(dc, "cascade_namespace", cascade)
        monkeypatch.setattr(dc.metrics_gauges, "set_lineage_lag", gauge)

    @property
    def lag(self) -> float:
        return self.gauges[dc.metrics_gauges.CASCADE_LAG]

    @property
    def purge_lag(self) -> float:
        return self.gauges[dc.metrics_gauges.DECISION_PURGE_LAG]


async def test_a_cut_page_marks_the_pass_behind_and_a_deferred_purge_does_not(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.workers.registry import worker_spec

    sweeps = _Sweeps(world, monkeypatch)
    world.edge_namespaces = [("o", "ns")]
    sweeps.results["ns"] = dc.SweepResult(left=2, purge_waiting_since=NOW - 600)
    out, ctx = await world.run()
    assert not ctx.behind and "page_cut" not in out
    assert dc._SEEN[("o", "ns")].behind  # swept again next pass, whatever moved
    assert sweeps.purge_lag == 600
    sweeps.results["ns"] = dc.SweepResult(cut=True)
    out, ctx = await world.run()
    assert ctx.behind and out["page_cut"] == 1
    assert sweeps.purge_lag == 0
    spec = worker_spec(dc.WORKER)
    assert spec.behind_interval_seconds == settings.decision_cascade_behind_interval_seconds


async def test_the_lag_is_the_oldest_of_fresh_work_work_left_and_namespaces_not_reached(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweeps = _Sweeps(world, monkeypatch)
    world.edge_namespaces = [("o", "a")]
    sweeps.results["a"] = dc.SweepResult(lag_s=240.0)
    await world.run()
    assert sweeps.lag == 240
    # Left with work half an hour ago, unswept since (nothing moved, not behind).
    dc._SEEN[("o", "a")].left_since = NOW - 1800
    dc._SEEN[("o", "a")].behind = False
    sweeps.results["a"] = dc.SweepResult()
    await world.run()
    assert sweeps.lag == 1800
    # A namespace the deadline share stopped the pass before, last visited 12 min ago.
    world.edge_namespaces = [("o", "a"), ("o", "b")]
    dc._SEEN[("o", "a")].left_since = None
    dc._SEEN[("o", "b")] = dc._Seen(checked_at=NOW - 720)

    async def slow(org: str, ns: str, doc_nss: Any, counts: Any, refused: Any, **kw: Any) -> None:
        world.clock.mono += world.deadline

    monkeypatch.setattr(dc, "sweep_namespace", slow)
    await world.run()
    assert sweeps.lag == 720


async def test_a_namespace_that_left_the_pass_is_no_lag(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its work left behind, or its purges waiting, were for decisions it no longer has
    (an erased namespace, a refused org). Fails when they keep the gauges up."""
    sweeps = _Sweeps(world, monkeypatch)
    world.edge_namespaces = [("o", "a")]
    dc._SEEN[("o", "erased")] = dc._Seen(left_since=NOW - 3600, purge_waiting_since=NOW - 3600)
    await world.run()
    assert sweeps.lag == 0 and sweeps.purge_lag == 0


async def test_the_fingerprints_are_read_once_per_org(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    real = decision_sources.document_fingerprints

    async def counted(org: str, namespaces: Any, **kw: Any) -> Any:
        reads.append(org)
        return await real(org, namespaces, **kw)

    monkeypatch.setattr(decision_sources, "document_fingerprints", counted)
    world.edge_namespaces = [("o1", n) for n in ("a", "b", "c")] + [("o2", n) for n in ("a", "b")]
    await world.run()
    assert reads == ["o1", "o2"] and world.mark_reads == ["o1", "o2"]


@pytest.mark.parametrize(("found", "cut"), [(2, False), (3, True)])
async def test_a_page_is_cut_only_when_the_read_found_more_than_its_bound(
    monkeypatch: pytest.MonkeyPatch, found: int, cut: bool
) -> None:
    """The read takes one key past the bound to see a cut. Fails when a namespace with
    exactly the bound's keys is marked behind."""
    monkeypatch.setattr(dc, "ROWS_PER_NAMESPACE", 2)
    rows = [decision_sources.Candidate(f"k{i}", "", (), False) for i in range(found)]
    decided: list[str] = []

    async def candidates(org: str, ns: str, doc_nss: Any, limit: int, **kw: Any) -> Any:
        assert limit == 3
        return rows

    async def read_batch(org: str, ns: str, part: Any, pass_id: str, counts: Any) -> Any:
        return SimpleNamespace(
            batch=SimpleNamespace(subjects=[]), records={}, authors={}, others=set()
        )

    async def decide(batch: Any, part: Any, *args: Any) -> None:
        decided.extend(r.memory_key for r in part)

    async def emit_many(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(decision_sources, "candidates", candidates)
    monkeypatch.setattr(dc, "_read_batch", read_batch)
    monkeypatch.setattr(dc, "_decide_batch", decide)
    monkeypatch.setattr(dc.audit, "emit_many", emit_many)
    res = await dc.cascade_namespace("o", "ns", ["docs"], Counter())
    assert res.cut is cut and decided == ["k0", "k1"]
