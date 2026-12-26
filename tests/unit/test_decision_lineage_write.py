"""The placement of a mined decision among the extractor's decisions of its scope
(`server.memory.app.decision_lineage_write`), over in-memory planes: what is a target,
when the model is asked, and what a restatement, a change and a proposal write, each on
the target read again under its lease."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import OverloadedError
from server.knowledge.app.removal_audit import address_sha256
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_lineage
from server.memory.app import decision_lineage_write as placing
from server.memory.app import decisions as svc
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_scope import scope_of
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.store import WriterRecord
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord

T0 = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
PASSAGE = "We will spill the hash table to disk once it passes the memory limit."
ME = (EXTRACTOR_AGENT, "-", "-")


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _inp(outcome: str = "Spill the hash table to disk") -> DecisionRecordInput:
    return DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome=outcome,
        reasoning="It runs out of memory",
    )


def _quotes(said: float = 5) -> tuple[Quote, ...]:
    return (Quote(PASSAGE, 1, "Ana", None, None, _at(said), ""),)


class _Planes:
    """The extractor's decisions, their edges and proposals, and what the placement wrote."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        # key -> (writer identity, record, said hours, record id, row)
        self.decisions: dict[str, dict[str, Any]] = {}
        # (key, similarity[, writer identity]) of each search hit, the key's writer's when
        # none is given; and the `agent` each search was made for.
        self.hits: list[tuple[Any, ...]] = []
        self.search_agents: list[str] = []
        self.replies: list[str | None] = []
        self.calls: list[str] = []
        self.edges: dict[str, list[LineageEdge]] = {}
        self.mined: list[LineageEdge] = []
        self.forms: list[str] = []  # each edge write's rewrite form
        # (key, record id, said time) of each said time given a version that stored none.
        self.stamped: list[tuple[str, str, datetime]] = []
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.folded: list[LineageEdge] = []
        self.pinned: list[tuple[list[LineageEdge], str]] = []
        self.pending: dict[str, list[Proposal]] = {}
        self.inserted: list[Proposal] = []
        self.states: list[tuple[str, str]] = []
        self.writes: list[tuple[str, bool, datetime]] = []
        self.write_errors: list[Exception] = []
        self.leases: list[str] = []
        self.searches = 0
        # How many proposal state rewrites to come miss: another writer moved the
        # proposal since its read, so it stays pending, one version on.
        self.state_misses = 0
        # Keys whose row is gone by the time the lease is held.
        self.gone_under_lease: set[str] = set()
        # Keys whose active record another writer replaced once the lease is held.
        self.rewritten_under_lease: set[str] = set()
        # Keys whose row a person marked wrong once the lease is held.
        self.rejected_under_lease: set[str] = set()
        # Words the blacklist refuses in a record's fields.
        self.blacklisted: set[str] = set()
        # Whether the lease is busy: taking it answers 503 OVERLOADED.
        self.lease_busy = False
        # Whether this document's stored edge moves before its rewrite lands.
        self.edge_moved = False
        # The section each placement call was made for.
        self.sections: list[str] = []
        self._patch(mp)

    def add(
        self,
        key: str,
        *,
        said: float | None = 1,
        ingested: float | None = None,
        identity: tuple[str, str, str] = ME,
        **row: Any,
    ):
        """A decision whose active record was said `said` hours in (None: it stores no said
        time) and written `ingested` hours in (its said time when None)."""
        record = {
            "category": "design:joins",
            "scenario": "Hash join memory",
            "outcome": "Spill the hash table to disk",
            "reasoning": "It runs out of memory",
        } | row.pop("record", {})
        self.decisions[key] = dict(
            identity=identity,
            record=record,
            said=said,
            ingested=said if ingested is None else ingested,
            rid=f"rid-{key}",
            row=SimpleNamespace(
                org="o",
                namespace="ns",
                agent=identity[0],
                user_id=identity[1],
                session_id=identity[2],
                memory_key=key,
                memory_id=f"id-{key}",
                pinned=row.pop("pinned", False),
                status=row.pop("status", "active"),
                tags=["decision"],
                files=[],
                verified_by="",
                verified_sha256="",
                content_sha256="sha-1",
                value="Decided spill.",
                version=7,
                source_resource_id="knowledge:docs/other.md#",
                memory_type="decision",
                **row,
            ),
        )
        self.hits.append((key, 0.9))

    def _patch(self, mp: pytest.MonkeyPatch) -> None:
        from server.memory.app import (
            blacklist_guard,
            decision,
            decision_current,
            decision_review,
            search,
        )
        from server.memory.store import decision_proposals, decision_sources
        from server.observability import audit

        planes = self

        async def memory_search(inp: Any) -> Any:
            planes.searches += 1
            planes.search_agents.append(inp.agent)
            results = []
            for key, similarity, *writer in planes.hits:
                d = planes.decisions.get(key)
                identity = writer[0] if writer else d["identity"] if d else ME
                if inp.agent in ("*", identity[0]):
                    hit = SimpleNamespace(memory_key=key, similarity=similarity)
                    hit._row_identity = identity  # the writer as the search's leg reads it
                    results.append(hit)
            return SimpleNamespace(results=results[: inp.top_k])

        def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
            return [
                DecisionRecord(
                    k,
                    json.dumps(d["record"]),
                    _at(d["ingested"]),
                    False,
                    d["rid"],
                    d["identity"],
                    None if d["said"] is None else _at(d["said"]),
                )
                for k in keys
                if (d := planes.decisions.get(k)) is not None
            ]

        async def active_records(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            if planes.leases:
                for k in planes.rewritten_under_lease & set(keys):
                    planes.decisions[k]["rid"] = f"rid-{k}-rewritten"
            return active(org, ns, keys)

        async def rows(idents: list[tuple[str, ...]], **kw: Any) -> dict[Any, Any]:
            return {
                i: planes.decisions[i[5]]["row"]
                for i in idents
                if i[5] in planes.decisions and planes.decisions[i[5]]["identity"] == i[2:5]
            }

        async def writer(org: str, ns: str, key: str, **kw: Any) -> WriterRecord | None:
            d = planes.decisions.get(key)
            if d is None or key in planes.gone_under_lease:
                return None
            return WriterRecord(*d["identity"], json.dumps(d["record"]), _at(d["ingested"]))

        async def get_by_key(ident: Any, key: str, **kw: Any) -> Any:
            d = planes.decisions.get(key)
            if d is None:
                return None
            if planes.leases and key in planes.rejected_under_lease:
                return SimpleNamespace(**{**vars(d["row"]), "status": "rejected"})
            return d["row"]

        async def edges_of(org: str, keys: list[Any], **kw: Any) -> dict[Any, Any]:
            return {k: list(planes.edges.get(k[4], [])) for k in keys}

        async def authors(org: str, ns: str, pairs: list[tuple[str, str]], **kw: Any) -> Any:
            return {k: "" for k, _sha in pairs}

        async def pin(org: str, edges: list[LineageEdge], rid: str, **kw: Any) -> int:
            planes.pinned.append((list(edges), rid))
            return len(edges)

        async def fold(org: str, edges: list[LineageEdge], **kw: Any) -> list[LineageEdge]:
            planes.folded += edges
            return list(edges)

        async def mined(
            org: str, pairs: list[tuple[Any, LineageEdge]], *, form: str = "plain"
        ) -> list[LineageEdge]:
            planes.forms.append(form)
            if planes.edge_moved:
                return [edge for _row, edge in pairs]
            for row, edge in pairs:
                planes.mined.append(edge)
                # As the store: the edge at the document's address is replaced where
                # `edge_wanted` replaces it, and else stays with nothing answered.
                stored = planes.edges.setdefault(edge.key[4], [])
                at = decision_lineage.stored_at(stored, edge.address)
                if at is not None and not decision_lineage.edge_wanted(
                    at, row, edge, placed=form == "placed"
                ):
                    continue
                stored[:] = [e for e in stored if e is not at] + [replace(edge, version=1)]
            return []

        async def pending_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            return {k: list(planes.pending.get(k, [])) for k in keys}

        async def insert(org: str, p: Proposal, **kw: Any) -> None:
            planes.inserted.append(p)
            if p.state == "pending":
                planes.pending.setdefault(p.key[4], []).append(p)

        async def set_state(org: str, p: Proposal, state: str, **kw: Any) -> bool:
            planes.states.append((p.proposal_id, state))
            pending = planes.pending.get(p.key[4], [])
            if planes.state_misses:
                planes.state_misses -= 1
                planes.pending[p.key[4]] = [
                    replace(q, version=q.version + 1) if q.proposal_id == p.proposal_id else q
                    for q in pending
                ]
                return False
            planes.pending[p.key[4]] = [q for q in pending if q.proposal_id != p.proposal_id]
            return True

        async def write_version(row: Any, w: Any, inp: Any, people: Any, **kw: Any) -> str:
            planes.writes.append((row.memory_key, kw["history"], kw["said_at"]))
            if planes.write_errors:
                raise planes.write_errors.pop(0)
            return f"new-{len(planes.writes)}"

        async def stamp_said(org: str, ns: str, key: str, rid: str, said: datetime) -> datetime:
            planes.stamped.append((key, rid, said))
            planes.decisions[key]["said"] = (said - T0).total_seconds() / 3600
            return said

        async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
            planes.audits.append((event_type, subject or {}))
            return "h"

        async def no_policy(org: str) -> dict[Any, int]:
            return {}

        async def enforce(*, org: str, namespace: str, value: str, policy: Any = None) -> None:
            if any(word in value for word in planes.blacklisted):
                raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

        @contextlib.asynccontextmanager
        async def lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> Any:
            if planes.lease_busy:
                raise OverloadedError("the decision is being reviewed", retry_after_s=1)
            planes.leases.append(memory_id)
            yield

        mp.setattr(search, "handle_memory_search", memory_search)
        mp.setattr(placing, "active_decision_records", active_records)
        mp.setattr(placing, "memory_rows_by_identity_keys", rows)
        mp.setattr(placing, "live_writer_record", writer)
        mp.setattr(placing, "get_by_key", get_by_key)
        mp.setattr(decision_sources, "edges_of_decisions", edges_of)
        mp.setattr(decision_sources, "content_authors", authors)
        mp.setattr(decision_sources, "pin_edges", pin)
        mp.setattr(decision_sources, "fold_edges", fold)
        mp.setattr(decision_lineage, "record_mined", mined)
        mp.setattr(decision_proposals, "pending_of", pending_of)
        mp.setattr(decision_proposals, "insert", insert)
        mp.setattr(decision_proposals, "set_state", set_state)
        mp.setattr(decision, "write_version", write_version)
        mp.setattr(decision_review, "review_lease", lease)
        mp.setattr(decision_current, "stamp_said", stamp_said)
        mp.setattr(audit, "emit", emit)
        mp.setattr(blacklist_guard, "capture_policy", no_policy)
        mp.setattr(blacklist_guard, "enforce_on_insert", enforce)

    def ctx(
        self,
        *,
        cited: tuple[str, ...] = (),
        texts: tuple[str, ...] = (PASSAGE,),
        widened: bool = True,
        **over: Any,
    ) -> placing.PlaceContext:
        planes = self

        async def classify(system: str, user: str, section: str) -> str | None:
            assert system == dx.LINEAGE_SYSTEM
            planes.calls.append(user)
            planes.sections.append(section)
            if planes.replies:
                return planes.replies.pop(0)
            found = json.loads(user)["recorded"]
            return json.dumps(
                {
                    "verdicts": [
                        {"id": f["id"], "verdict": "same", "quotes": [PASSAGE]} for f in found
                    ]
                }
            )

        ctx = placing.PlaceContext(
            org="o",
            scope=scope_of("ns"),
            doc_namespace="docs",
            source_uri="thread.md",
            section="",
            doc_revision=3,
            doc_metadata={"source_kind": "slack", "source_item_type": "slack_thread"},
            doc_user_id="u1",
            item_time=_at(5),
            texts=texts,
            cited=frozenset(cited),
            classify=classify,
            widened=widened,
        )
        return replace(ctx, **over)


async def _placed(
    ctx: placing.PlaceContext,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: Any,
    names: tuple[str, ...] = (),
) -> placing.Placed | None:
    """The candidate placed with its own search, as the extractor places one."""
    hits = placing.CandidateHits(ctx.org, ctx.scope.store, inp, top_k=20, rolling=False)
    return await placing.place_candidate(ctx, inp, quotes, people, hits, names=names)


def _verdict(key: str, verdict: str, quotes: list[str] | None = None) -> str:
    return json.dumps(
        {"verdicts": [{"id": key, "verdict": verdict, "quotes": quotes or [PASSAGE]}]}
    )


@pytest.fixture
def planes(monkeypatch: pytest.MonkeyPatch) -> _Planes:
    return _Planes(monkeypatch)


def _key() -> str:
    return svc.decision_key("design:joins", "Hash join memory")


async def test_a_restatement_adds_an_edge_on_the_current_version(planes: _Planes) -> None:
    planes.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    (edge,) = planes.mined
    assert (edge.stance, edge.record_ids, edge.source_uri) == (
        "restates",
        ("rid-decision:other",),
        "thread.md",
    )
    assert edge.said_at == _at(5) and edge.speaker == "Ana" and edge.doc_user_id == "u1"
    assert {q.record_id for q in edge.quotes} == {"rid-decision:other"}
    assert planes.leases == ["id-decision:other"] and len(planes.calls) == 1


async def test_with_the_gate_off_every_candidate_is_new_and_nothing_is_read(
    planes: _Planes,
) -> None:
    planes.add("decision:other")
    ctx = planes.ctx(widened=False)
    assert await _placed(ctx, _inp(), _quotes(), None) is None
    assert planes.searches == 0 and planes.calls == []


async def test_an_unverified_same_reads_different(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [_verdict("decision:other", "same", ["words the thread never said"])]
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.mined == [] and planes.leases == []


async def test_a_decision_this_document_holds_an_edge_on_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:other")
    ctx = planes.ctx(cited=("decision:other",))
    assert await _placed(ctx, _inp(), _quotes(), None) is None
    assert planes.calls == [] and planes.mined == []


async def test_another_writers_decision_is_no_target_and_costs_no_call(planes: _Planes) -> None:
    planes.add("decision:theirs", identity=("claude-code", "-", "-"))
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.calls == []


async def test_the_extractors_decisions_are_targets_past_closer_ones_of_other_writers(
    planes: _Planes,
) -> None:
    """Fails when the placement compares the candidate with the first keys of the every-
    writer search rather than with the extractor's decisions among them: a namespace
    whose people write decisions close to the candidate would hide the extractor's."""
    for n in range(placing.LINEAGE_CANDIDATES + 1):
        planes.add(f"decision:theirs{n}", identity=("alice-agent", "-", "-"))
    planes.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    (call,) = planes.calls
    assert [f["id"] for f in json.loads(call)["recorded"]] == ["decision:other"]
    assert planes.searches == 1


async def test_an_extractors_decision_other_writers_crowd_out_is_found_by_its_own_search(
    planes: _Planes,
) -> None:
    """Fails when the placement looks for the extractor's decisions only among the rows
    of a search other writers' decisions filled: the candidate would be written again
    under its own key beside the decision it restates."""
    from server.memory.app.search.scoring import per_key_fetch

    for n in range(per_key_fetch(placing.LINEAGE_CANDIDATES)):
        planes.add(f"decision:theirs{n}", identity=("alice-agent", "-", "-"))
    planes.add("decision:other")
    hits = placing.CandidateHits("o", "ns", _inp(), top_k=1, rolling=False)
    placed = await placing.place_candidate(planes.ctx(), _inp(), _quotes(), None, hits)
    assert placed == placing.Placed("restated", "decision:other")
    assert planes.search_agents == ["*", EXTRACTOR_AGENT]


async def test_a_key_another_writer_also_holds_ranks_at_the_extractors_own_row(
    planes: _Planes,
) -> None:
    """Fails when a decision is ranked by another writer's row under its key rather than
    by the extractor's own row: the model's verdicts would go to the wrong target first."""
    planes.add("decision:near")
    planes.add("decision:shared")
    planes.hits = [
        ("decision:shared", 0.99, ("alice-agent", "-", "-")),
        ("decision:near", 0.8),
        ("decision:shared", 0.5),
    ]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:near")
    (call,) = planes.calls
    assert [f["id"] for f in json.loads(call)["recorded"]] == ["decision:near", "decision:shared"]


async def test_another_scope_is_no_target(planes: _Planes) -> None:
    planes.add("decision:listed", record={"scope": "list-1"})
    assert await _placed(planes.ctx(), _inp(), _quotes(), None) is None
    assert planes.calls == []


async def test_a_target_gone_since_the_search_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.gone_under_lease.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == []


async def test_a_lost_call_defers(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.replies = [None]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    # The lost call is reported by the call itself.
    assert placed == placing.Placed("deferred") and planes.leases == []


async def test_a_later_change_is_the_current_version_and_pins_the_old_edges(
    planes: _Planes,
) -> None:
    planes.add("decision:other", said=1)
    planes.edges["decision:other"] = [_author_edge()]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.writes == [("decision:other", False, _at(5))]
    ((pinned, rid),) = planes.pinned
    assert rid == "rid-decision:other" and pinned[0].source_uri == "a.md"
    edge = planes.mined[-1]
    assert (edge.stance, edge.record_ids) == ("changes", ("new-1",))


async def test_an_earlier_change_goes_to_history(planes: _Planes) -> None:
    planes.add("decision:other", said=8)
    planes.edges["decision:other"] = [_author_edge(said=8)]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("history", "decision:other")
    assert planes.writes == [("decision:other", True, _at(5))]
    ((pinned, rid),) = planes.pinned
    assert rid == "rid-decision:other" and [e.source_uri for e in pinned] == ["a.md"]


async def test_a_moved_decision_is_placed_again_once_then_deferred(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    conflict = HTTPException(status_code=409, detail={"code": "PRECONDITION_FAILED"})
    planes.write_errors = [conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed.kind == "version" and len(planes.writes) == 2
    planes.writes.clear()
    planes.write_errors = [conflict, conflict]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert (
        placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
        and len(planes.writes) == 2
    )


@pytest.mark.parametrize("order", ["newest_first", "oldest_first"])
async def test_proposals_on_a_frozen_decision_keep_the_latest_said_pending(
    planes: _Planes, order: str
) -> None:
    planes.add("decision:other", said=1, pinned=True)
    saids = [9, 6] if order == "newest_first" else [6, 9]
    for said in saids:
        planes.replies = [_verdict("decision:other", "changes")]
        placed = await _placed(planes.ctx(), _inp(f"Spill at {said}"), _quotes(said), None)
        assert placed == placing.Placed("proposal", "decision:other")
    assert planes.writes == []
    (pending,) = planes.pending["decision:other"]
    assert pending.said_at == _at(9) and pending.base_record_id == "rid-decision:other"
    others = [p for p in planes.inserted if p.proposal_id != pending.proposal_id]
    superseded = {pid for pid, state in planes.states if state == "superseded"}
    assert all(p.state == "superseded" or p.proposal_id in superseded for p in others)
    assert {e.record_ids[0] for e in planes.mined} == {p.proposal_id for p in planes.inserted}


@pytest.mark.parametrize(("misses", "kind"), [(1, "proposal"), (2, "deferred")])
async def test_a_pending_proposal_that_moved_since_its_read_is_read_again_once(
    planes: _Planes, misses: int, kind: str
) -> None:
    """Fails when a new proposal is stored though the supersede of the pending one did not
    land (it moved since its read): the key would hold two pending proposals; or when a
    supersede that keeps missing does not defer the placement."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at 6"), _quotes(6), None)
    (first,) = planes.inserted
    planes.state_misses = misses
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at 9"), _quotes(9), None)
    assert placed.kind == kind and planes.states == [(first.proposal_id, "superseded")] * 2
    (pending,) = planes.pending["decision:other"]
    assert pending.said_at == (_at(9) if kind == "proposal" else _at(6))
    assert len(planes.inserted) == (2 if kind == "proposal" else 1)


@pytest.mark.parametrize("misses", [1, 2])
async def test_a_deleted_decisions_pending_proposals_are_superseded(
    planes: _Planes, misses: int
) -> None:
    """Fails when a proposal stays pending on a decision the retire step deleted: a later
    decision under the key would show it as its own; or when a supersede that keeps
    missing is not reported."""
    from server.core.errors import PreconditionFailedError

    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at 6"), _quotes(6), None)
    (proposal,) = planes.inserted
    planes.state_misses = misses
    if misses == 2:
        with pytest.raises(PreconditionFailedError):
            await placing.supersede_pending("o", proposal.key)
    else:
        await placing.supersede_pending("o", proposal.key)
        assert planes.pending["decision:other"] == []
    assert planes.states == [(proposal.proposal_id, "superseded")] * 2


async def test_past_the_cap_the_new_source_folds_the_earliest_restatement(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_decision_lineage_max_sources", 2)
    planes.add("decision:other")
    planes.edges["decision:other"] = [
        _author_edge(),
        replace(_author_edge("b.md", 2), stance="restates", record_ids=("rid-decision:other",)),
    ]
    await _placed(planes.ctx(), _inp(), _quotes(5), None)
    assert [e.source_uri for e in planes.folded] == ["b.md"]


def _author_edge(uri: str = "a.md", said: float = 1) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=("ns", *ME, "decision:other"),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="id-decision:other",
        section="",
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
        version=4,
        said_at=_at(said),
        stance="states",
    )


async def test_the_candidates_own_key_is_a_target_the_search_did_not_return(
    planes: _Planes,
) -> None:
    planes.add(_key())
    planes.hits.clear()
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", _key())
    assert json.loads(planes.calls[0])["recorded"][0]["id"] == _key()


async def test_a_restatement_pins_the_authors_edge_to_the_version_it_states(
    planes: _Planes,
) -> None:
    """Fails when the edge of the document that first stated a decision still names no
    version once another document restates it: its own run would then read it as the
    decision's only source and revise the decision in place."""
    planes.add("decision:other")
    planes.edges["decision:other"] = [replace(_author_edge(), stance="")]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("restated", "decision:other")
    ((pinned, rid),) = planes.pinned
    assert [e.source_uri for e in pinned] == ["a.md"] and rid == "rid-decision:other"


async def test_an_edge_that_moves_before_its_pin_defers_the_candidate(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import decision_sources

    async def moved(org: str, edges: list[LineageEdge], rid: str, **kw: Any) -> int:
        planes.pinned.append((list(edges), rid))
        return 0

    monkeypatch.setattr(decision_sources, "pin_edges", moved)
    planes.add("decision:other")
    planes.edges["decision:other"] = [_author_edge()]
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert len(planes.pinned) == 2 and planes.mined == []


async def test_a_target_holding_another_record_than_the_one_judged_defers(
    planes: _Planes,
) -> None:
    """Fails when a verdict the model gave on one version is applied to the version another
    writer put in its place since: a restating edge would name a version the document
    never stated, or a change would be written over it."""
    planes.add("decision:other")
    planes.rewritten_under_lease.add("decision:other")
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == [] and planes.writes == []


async def test_a_busy_lease_defers_the_candidate(planes: _Planes) -> None:
    planes.add("decision:other")
    planes.lease_busy = True
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "decision:other", "its review lease was busy")
    assert planes.mined == []


async def test_the_placement_call_names_the_candidates_section(planes: _Planes) -> None:
    planes.add("decision:other")
    await _placed(planes.ctx(section="Storage > Retries"), _inp(), _quotes(), None)
    assert planes.sections == ["Storage > Retries"]


async def test_a_change_is_said_when_its_outcome_was_said(planes: _Planes) -> None:
    """Fails when a version is ordered by a later reasoning quote's time while the key's
    first version took its outcome quote's: one candidate would read two times."""
    planes.add("decision:other", said=1)
    planes.replies = [_verdict("decision:other", "changes")]
    quotes = (*_quotes(5), Quote(PASSAGE, 2, "Ben", None, None, _at(7), ""))
    placed = await _placed(planes.ctx(), _inp("Spill at half"), quotes, None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.writes == [("decision:other", False, _at(5))]
    assert planes.mined[-1].said_at == _at(5)


async def test_a_change_from_one_of_its_sources_is_placed_with_no_search_or_call(
    planes: _Planes,
) -> None:
    """Fails when a document that is a source of a decision and now states it otherwise
    has its change placed by a search or a model call, or when its stored edge is not
    rewritten to name the change alone, stance `changes`: the edge would keep naming the
    version it no longer states."""
    planes.add("decision:other", said=1)
    planes.edges["decision:other"] = [
        replace(_author_edge("thread.md"), record_ids=("rid-decision:other",), stance="restates")
    ]
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.searches == 0 and planes.calls == []
    assert planes.writes == [("decision:other", False, _at(5))]
    edge = planes.mined[-1]
    assert (edge.stance, edge.record_ids, edge.source_uri) == ("changes", ("new-1",), "thread.md")
    assert {q.record_id for q in edge.quotes} == {"new-1"} and planes.forms == ["placed"]


@pytest.mark.parametrize(
    "stored", [{"cause": "erasure"}, {"state": "refused"}, {"state": "kept", "kept_by": "pinned"}]
)
async def test_a_change_onto_an_edge_the_write_may_not_replace_defers_before_any_write(
    planes: _Planes, stored: dict[str, str]
) -> None:
    """Fails when a placement writes a version onto a decision whose edge of this document
    a fresh edge never replaces (erasure-stamped, refused or kept): no edge of the
    document would name the version, so its next mining would judge the old statement
    again and write yet another version from a source an erasure stamped or a person
    kept; or when such a deferral asks for a mining of the same revision, which finds
    the same edge."""
    planes.add("decision:other", said=1)
    authored = replace(_author_edge("thread.md"), record_ids=("rid-decision:other",))
    planes.edges["decision:other"] = [replace(authored, stance="restates", **stored)]
    row = planes.decisions["decision:other"]["row"]
    placed = await placing.place_change(planes.ctx(), row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other")
    assert planes.writes == [] and planes.inserted == [] and planes.mined == []
    assert planes.pinned == [] and planes.audits == []


async def test_a_version_or_a_proposal_leaves_its_audit_row(planes: _Planes) -> None:
    """Fails when a version or a proposal the placement writes leaves no audit row, or one
    that holds the decision's text or its document's address, which outlives the
    document's erasure."""
    planes.add("decision:other", said=1)
    planes.add("decision:pinned", said=1, pinned=True)
    for key in ("decision:other", "decision:pinned"):
        planes.hits = [(key, 0.9)]
        planes.replies = [_verdict(key, "changes")]
        await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    (proposal,) = planes.inserted
    assert [(e, s["action"], s["memory_key"], s["record_id"]) for e, s in planes.audits] == [
        ("decision.version", "version", "decision:other", "new-1"),
        ("decision.version", "proposal", "decision:pinned", proposal.proposal_id),
    ]
    hashed = address_sha256("thread.md")
    assert all(s["address_sha256"] == hashed and s["edge_landed"] for _e, s in planes.audits)
    stored = json.dumps([s for _e, s in planes.audits])
    assert "Spill at half" not in stored and "thread.md" not in stored


@pytest.mark.parametrize(("verdict", "audited"), [("same", []), ("changes", [False])])
async def test_an_edge_that_does_not_land_defers_the_placement(
    planes: _Planes, verdict: str, audited: list[bool]
) -> None:
    """Fails when a placement whose edge did not land (this document's stored edge moved
    since its read) is reported or folds the lineage: the extractor would count the
    document as a source of a version no edge of it supports, and the retire step would
    keep the change it placed apart from the edge that names it; or when the version a
    change wrote before it leaves no audit row saying its edge did not land."""
    planes.add("decision:other", said=1)
    planes.edge_moved = True
    planes.replies = [_verdict("decision:other", verdict)]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    edge_moved = "this document's edge on it moved since it was read"
    assert placed == placing.Placed("deferred", "decision:other", edge_moved)
    assert planes.forms == ["placed"] and planes.folded == []
    assert [s["edge_landed"] for _e, s in planes.audits] == audited


async def test_a_version_that_stores_no_said_time_takes_its_author_edges_before_a_change(
    planes: _Planes,
) -> None:
    """Fails when a change is placed against the ingest time of a decision mined before
    versions were kept rather than when its document said it: a change said between the
    two would go to history, and the older version would stay current."""
    planes.add("decision:other", said=None, ingested=9)
    planes.edges["decision:other"] = [replace(_author_edge(), said_at=None, item_time=_at(1))]
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("version", "decision:other")
    assert planes.stamped == [("decision:other", "rid-decision:other", _at(1))]
    assert planes.writes == [("decision:other", False, _at(5))]


async def test_a_restatement_gives_no_version_a_said_time(planes: _Planes) -> None:
    planes.add("decision:other", said=None, ingested=9)
    planes.edges["decision:other"] = [replace(_author_edge(), said_at=None, item_time=_at(1))]
    placed = await _placed(planes.ctx(), _inp(), _quotes(5), None)
    assert placed == placing.Placed("restated", "decision:other")
    assert planes.stamped == [] and planes.audits == []


async def test_a_change_from_one_of_its_sources_waits_before_the_gate(planes: _Planes) -> None:
    planes.add("decision:other", said=1)
    row = planes.decisions["decision:other"]["row"]
    ctx = planes.ctx(widened=False)
    placed = await placing.place_change(ctx, row, _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other")
    assert planes.leases == [] and planes.writes == []


async def test_a_meeting_a_chat_and_an_issue_thread_are_one_decisions_sources_by_said_time(
    planes: _Planes,
) -> None:
    """Fails when a decision stated in a meeting, then a chat thread, then an issue thread
    of one namespace is not one decision with three sources ordered by said time, or when
    the issue thread's edge does not read `issue` once every server serves it."""
    planes.add("decision:other")
    planes.edges["decision:other"] = [
        replace(_author_edge("meeting.vtt"), origin="meeting", item_type="meeting_transcript")
    ]
    chat = planes.ctx(item_time=_at(2))
    issue = planes.ctx(
        source_uri="issue-12",
        item_time=_at(3),
        doc_metadata={"source_kind": "tracker", "source_item_type": "issue_thread"},
    )
    for ctx, said in ((issue, 3), (chat, 2)):
        placed = await _placed(ctx, _inp(), _quotes(said), None)
        assert placed == placing.Placed("restated", "decision:other")
    edges = sorted(planes.edges["decision:other"], key=lambda e: e.said_at or T0)
    assert [(e.source_uri, e.origin) for e in edges] == [
        ("meeting.vtt", "meeting"),
        ("thread.md", "chat"),
        ("issue-12", "issue"),
    ]
    assert [e.stance for e in edges] == ["states", "restates", "restates"]


def _people() -> Any:
    from server.memory.domain.decision_people import People, PersonRef

    return People(
        decision_maker=PersonRef("Ana Ruiz", ("pk-ana",)),
        decision_maker_basis="stated",
        owner=PersonRef("Ben Ode", ("pk-ben",)),
        owner_basis="stated",
    )


@pytest.mark.parametrize(("current", "history"), [(1, False), (8, True)])
async def test_a_version_carries_the_people_and_names_the_extractor_checked(
    planes: _Planes, monkeypatch: pytest.MonkeyPatch, current: float, history: bool
) -> None:
    """Fails when a version reaches its write without the people or the entity names of
    the candidate: a current version's row would lose them."""
    from server.memory.app import decision

    people = _people()
    seen: list[Any] = []

    async def write_version(row: Any, w: Any, inp: Any, got: Any, **kw: Any) -> str:
        seen.append((got, kw["history"], kw["names"]))
        return "new-1"

    monkeypatch.setattr(decision, "write_version", write_version)
    planes.add("decision:other", said=current)
    planes.replies = [_verdict("decision:other", "changes")]
    await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), people, ("hash join",))
    assert seen == [(people, history, ("hash join",))]


async def test_a_proposal_holds_the_people_the_extractor_checked(planes: _Planes) -> None:
    from server.memory.domain.decision_people import read_people, to_record

    people = _people()
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), people)
    assert placed.kind == "proposal"
    (proposal,) = planes.inserted
    record = json.loads(proposal.record_json)
    assert {k: record[k] for k in to_record(people)} == to_record(people)
    assert read_people(record, writer_agent=EXTRACTOR_AGENT) == people


async def test_an_unreadable_reply_defers_for_a_mining_of_the_same_revision(
    planes: _Planes,
) -> None:
    """Fails when a reply the placement cannot read defers the candidate with no reason to
    mine the same revision again: nothing would report it, the source's sync would settle
    the document, and a transcript or a closed thread, whose revision never changes,
    would lose the decision."""
    planes.add("decision:other")
    planes.replies = ['{"verdicts": [{"id": "decision:other", "verd']
    placed = await _placed(planes.ctx(), _inp(), _quotes(), None)
    assert placed == placing.Placed("deferred", "", "the model's placement reply could not be read")
    assert planes.leases == [] and planes.mined == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_decision_a_person_marked_wrong_is_no_target(planes: _Planes, verdict: str) -> None:
    """Fails when a decision a person marked wrong is a target: a restatement would add a
    source to it, and a change would write it back as active, reversing the person's
    Contract."""
    planes.add(_key(), status="rejected")
    planes.replies = [_verdict(_key(), verdict)]
    assert await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None) is None
    assert planes.calls == [] and planes.leases == []
    assert planes.mined == [] and planes.writes == [] and planes.inserted == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_decision_marked_wrong_since_the_search_defers(
    planes: _Planes, verdict: str
) -> None:
    planes.add("decision:other")
    planes.rejected_under_lease.add("decision:other")
    planes.replies = [_verdict("decision:other", verdict)]
    placed = await _placed(planes.ctx(), _inp("Spill at half"), _quotes(5), None)
    assert placed == placing.Placed("deferred", "decision:other", "it moved since it was read")
    assert planes.mined == [] and planes.writes == [] and planes.inserted == []


async def test_a_proposal_the_blacklist_refuses_writes_nothing(planes: _Planes) -> None:
    """Fails when a proposal stores mined text the blacklist refuses on memory.set: the
    refusal would land as a pending change a reviewer is offered."""
    planes.add("decision:other", said=1, pinned=True)
    planes.replies = [_verdict("decision:other", "changes")]
    planes.blacklisted = {"forbidden"}
    with pytest.raises(HTTPException) as refused:
        await _placed(planes.ctx(), _inp("Spill the forbidden table"), _quotes(5), None)
    assert refused.value.status_code == 422
    assert planes.inserted == [] and planes.states == [] and planes.mined == []


@pytest.mark.parametrize("verdict", ["same", "changes"])
async def test_a_placed_edge_carries_the_check_flags_of_the_version_it_supports(
    planes: _Planes, verdict: str
) -> None:
    """Fails when an edge a placement writes from a meeting carries no check flags: a
    transcript is not mined again, so its words to check against the recording would
    never be found; or when its flags are found in another version's words than the one
    it supports."""
    from server.memory.domain.lineage import CheckFlag

    seen: list[tuple[str, tuple[Quote, ...]]] = []

    async def flags(fields: Any, quotes: tuple[Quote, ...]) -> tuple[CheckFlag, ...]:
        seen.append((fields["outcome"], quotes))
        return (CheckFlag("number", "half", "outcome", None, 9, 13, None, None, ""),)

    planes.add("decision:other", said=1)
    planes.replies = [_verdict("decision:other", verdict)]
    await _placed(planes.ctx(check_flags=flags), _inp("Spill at half"), _quotes(5), None)
    edge = planes.mined[-1]
    assert [f.text for f in edge.check_flags] == ["half"]
    ((outcome, quotes),) = seen
    stated = "Spill the hash table to disk" if verdict == "same" else "Spill at half"
    assert outcome == stated and quotes == edge.quotes
