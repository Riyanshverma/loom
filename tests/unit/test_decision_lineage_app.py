"""The lineage app (`server.memory.app.decision_lineage`): the edge `record_mined` writes
for a mined row, which stored edge it may replace, and what a removal of documents would
do to their decisions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.store import steps_lineage
from server.knowledge.app import document_removals, document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import Removal
from server.memory.api.models_crud import MemoryRestoreOutput
from server.memory.app import decision_lineage
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
M2 = "00000000-0000-0000-0000-0000000000a2"
QUOTE = Quote("ship it now", None, "", None, None, None, "")


def _row(key: str = "decision:k", uri: str = "a.md", **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="o",
        namespace="ns",
        agent=AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=M2,
        version=42,
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha-now",
        value="Decided.",
        tags=["decision"],
        source_resource_id=f"knowledge:docs/{uri}#Intro",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _edge(row: Any, uri: str = "a.md", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=decision_lineage.memory_key_of(row),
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
        version=7,
    )
    base.update(over)
    return LineageEdge(**base)


class _Store:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, edges: list[LineageEdge]) -> None:
        self.edges = edges
        self.reads = 0
        self.inserts = 0
        self.writes: list[LineageEdge] = []
        self.rewrites: list[tuple[LineageEdge, int]] = []
        self.landed = True
        self.forms: list[str] = []  # each rewrite's form
        monkeypatch.setattr(decision_sources, "edges_of_decisions", self.edges_of_decisions)
        monkeypatch.setattr(decision_sources, "write_edges", self.write_edges)
        monkeypatch.setattr(decision_sources, "rewrite_edges", self.rewrite_edges)

    async def edges_of_decisions(self, org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        self.reads += 1
        out: dict[Any, list[LineageEdge]] = {}
        for e in self.edges:
            if e.key in keys:
                out.setdefault(e.key, []).append(e)
        return out

    async def write_edges(self, edges: Any, **kw: Any) -> None:
        self.inserts += bool(edges)
        self.writes.extend(edges)

    async def rewrite_edges(self, pairs: Any, **kw: Any) -> list[LineageEdge]:
        self.rewrites.extend(pairs)
        self.forms.append(kw.get("form", "plain"))
        return [] if self.landed else [e for e, _over in pairs]


def _fresh(row: Any, uri: str = "a.md", **md: Any) -> LineageEdge:
    return decision_lineage.fresh_edge(
        "o",
        row,
        doc_namespace="docs",
        source_uri=uri,
        section="Intro",
        doc_revision=3,
        doc_metadata=md,
        quotes=[QUOTE],
        check_flags=(),
    )


async def _mine(row: Any, uri: str = "a.md", **md: Any) -> None:
    await decision_lineage.record_mined("o", [(row, _fresh(row, uri, **md))])


@pytest.mark.parametrize(("md", "owner"), [({"_user_id": "u"}, "u"), ({}, "")])
async def test_the_edge_records_the_documents_owner(
    monkeypatch: pytest.MonkeyPatch, md: dict[str, Any], owner: str
) -> None:
    st = _Store(monkeypatch, [])
    await _mine(_row(), **md)
    (edge,) = st.writes
    assert edge.doc_user_id == owner


@pytest.mark.parametrize(
    ("stored", "row", "action"),
    [
        ({"state": "refused"}, {}, None),
        ({"state": "kept", "kept_by": "pinned"}, {}, None),
        ({"state": "retired", "cause": "deleted"}, {"tombstoned_at": "2026-01-01"}, None),
        ({"state": "retired", "cause": "deleted"}, {}, "rewrite"),
        ({"state": "deleted", "source_uri": ""}, {}, "write"),
        (
            {"state": "live", "quotes": (Quote("old", None, "", None, None, None, ""),)},
            {},
            "rewrite",
        ),
        (None, {}, "write"),
    ],
    ids=["refused", "kept", "retired, row gone", "retired", "deleted", "live", "none"],
)
async def test_record_mined_replaces_only_what_it_may(
    monkeypatch: pytest.MonkeyPatch, stored: Any, row: dict[str, Any], action: str | None
) -> None:
    mined = _row(**row)
    st = _Store(monkeypatch, [] if stored is None else [_edge(mined, **stored)])
    await _mine(mined)
    if action is None:
        assert st.writes == [] and st.rewrites == []
        return
    (edge,) = st.writes if action == "write" else [e for e, _ in st.rewrites]
    assert (edge.state, edge.cause, edge.memory_id) == ("live", "", M2)
    assert edge.quotes == (QUOTE,) and edge.doc_revision == 3 and edge.judged_version == 42
    if action == "rewrite":
        assert st.rewrites[0][1] == 7 and st.writes == []
    else:
        assert st.rewrites == []


@pytest.mark.parametrize(
    ("stored", "row", "left"),
    [
        ({"state": "refused"}, {}, True),
        ({"cause": "erasure"}, {}, True),
        ({"state": "kept", "kept_by": "pinned"}, {}, True),
        ({"state": "retired", "cause": "deleted"}, {"tombstoned_at": "2026-01-01"}, True),
        ({"state": "retired", "cause": "deleted"}, {}, False),
        ({"state": "kept", "kept_by": "pinned", "memory_id": M1}, {}, False),
        ({}, {}, False),
    ],
    ids=["refused", "erasure", "kept", "retired, row gone", "retired", "earlier kept", "live"],
)
def test_a_fresh_edge_leaves_as_stored_only_what_it_never_replaces(
    stored: dict[str, Any], row: dict[str, Any], left: bool
) -> None:
    mined = _row(**row)
    assert decision_lineage.left_as_stored(_edge(mined, **stored), mined) is left


async def test_the_edges_of_a_run_are_one_read_and_one_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when recording the edges of several rows reads or inserts once per row."""
    rows = [
        _row(f"decision:k{i}", memory_id=f"00000000-0000-0000-0000-00000000000{i}")
        for i in range(3)
    ]
    stale = _edge(rows[2], quotes=(Quote("old", None, "", None, None, None, ""),))
    st = _Store(monkeypatch, [stale])
    await decision_lineage.record_mined("o", [(row, _fresh(row)) for row in rows])
    assert (st.reads, st.inserts) == (1, 1)
    assert [e.key[4] for e in st.writes] == ["decision:k0", "decision:k1"]
    assert [(e.key[4], over) for e, over in st.rewrites] == [("decision:k2", 7)]


async def test_a_remine_at_a_new_revision_is_one_read_one_rewrite_and_one_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrites of a run's changed edges go one statement per edge: every
    stored edge of a document re-mined at a new revision differs from the fresh one."""
    rows = [
        _row(f"decision:k{i}", memory_id=f"00000000-0000-0000-0000-00000000000{i}")
        for i in range(3)
    ]
    stored = [_edge(row) for row in rows]
    read = [decision_sources._row(e, e.version) | {"changed_at": None} for e in stored]
    back = [
        {
            "namespace": "ns",
            "agent": AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_key": e.key[4],
            "doc_namespace": "docs",
            "source_uri": "a.md",
            "version": e.version + 1,
            "memory_id": e.memory_id,
            "state": "live",
            "cause": "",
            "doc_revision": 3,
            "pass_id": "",
        }
        for e in stored
    ]
    ch = RecordingCH().on("source_uri, memory_id", read).on("source_uri, version", back)
    monkeypatch.setattr(decision_sources, "_default_client", lambda: ch)
    missed = await decision_lineage.record_mined("o", [(row, _fresh(row)) for row in rows])
    assert missed == []
    assert [s.kind for s in ch.calls] == ["query_all", "execute", "query_all"]
    assert len(ch.calls[1].params["keys"]) == 3


async def test_record_mined_answers_the_rewrites_that_did_not_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row()
    st = _Store(monkeypatch, [_edge(row, quotes=())])
    st.landed = False
    fresh = _fresh(row)
    assert await decision_lineage.record_mined("o", [(row, fresh)]) == [fresh]


async def test_a_placement_rewrites_an_edge_that_differs_in_what_it_supports_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a placement onto a decision this document is a source of leaves its
    stored edge naming the version and stance it stored because its words read alike, or
    when a re-mine rewrites an edge for its versions or stance."""
    row = _row()
    fresh = replace(_fresh(row), record_ids=("v3",), stance="changes")
    stored = replace(fresh, record_ids=("v2",), stance="restates", version=7)
    st = _Store(monkeypatch, [stored])
    await decision_lineage.record_mined("o", [(row, fresh)])
    assert st.rewrites == []
    await decision_lineage.record_mined("o", [(row, fresh)], form="placed")
    assert st.rewrites == [(fresh, 7)] and st.forms == ["plain", "placed"]


async def test_an_earlier_edge_at_another_address_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row(uri="b.md")
    earlier = _edge(row, "a.md", memory_id=M1, state="retired", cause="deleted")
    st = _Store(monkeypatch, [earlier])
    await _mine(row, "b.md")
    (edge,) = st.writes
    assert (edge.source_uri, edge.memory_id, edge.state) == ("b.md", M2, "live")
    assert st.rewrites == []


@pytest.mark.parametrize(
    ("stored", "rewritten"),
    [
        ({"state": "live"}, True),
        ({"state": "retired", "cause": "deleted"}, True),
        ({"state": "kept", "kept_by": "pinned", "cause": "unknown"}, True),
        ({"state": "refused"}, False),
        ({"state": "retired", "cause": "erasure"}, False),
    ],
)
async def test_an_earlier_incarnations_edge_at_the_address(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], rewritten: bool
) -> None:
    row = _row()
    st = _Store(monkeypatch, [_edge(row, memory_id=M1, **stored)])
    await _mine(row)
    assert st.writes == []
    if rewritten:
        ((edge, over),) = st.rewrites
        assert over == 7 and (edge.memory_id, edge.state, edge.cause) == (M2, "live", "")
    else:
        assert st.rewrites == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_rewrite_over_a_version_stamped_since_lands_nothing(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("decision_sources"), ddl("documents"))
    row = _row()
    read = _edge(row, memory_id=M1, state="retired", cause="deleted", doc_user_id="u")
    await ch.insert(decision_sources.TABLE, [decision_sources._row(read, read.version)])
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    fresh = replace(read, memory_id=M2, state="live", cause="", quotes=(QUOTE,))
    assert await decision_sources.rewrite_edges([(fresh, read.version)], ch=ch) == [fresh]
    (head,) = await ch.query_all("SELECT cause, quotes FROM loom.decision_sources FINAL")
    assert head == {"cause": "erasure", "quotes": "[]"}


class _Removal:
    """Edges of documents, rows, authors and heads for `removal_effects`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rows = {
            "unfrozen": _row("decision:unfrozen"),
            "pinned": _row("decision:pinned", pinned=True),
            "elsewhere": _row("decision:elsewhere"),
            "hidden": _row("decision:hidden", namespace="secret"),
            "unknown": _row("decision:unknown"),
        }
        self.rows = {decision_lineage.memory_key_of(r): r for r in rows.values()}
        doc_edges = [_edge(r) for r in rows.values()]
        other = _edge(rows["elsewhere"], "b.md")

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            return [e for e in doc_edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            out: dict[Any, list[LineageEdge]] = {}
            for e in [*doc_edges, other]:
                if e.key in keys:
                    out.setdefault(e.key, []).append(e)
            return out

        async def by_identity(keys: Any, **kw: Any) -> Any:
            return {k: self.rows[k[1:]] for k in keys if k[1:] in self.rows}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            return {k: "worker:knowledge-source-sync" for k, _ in pairs if k != "decision:unknown"}

        async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
            return ns != "secret"

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
            live = HeadFacts(1, False, None, "-", "d", 1, {}, ())
            return {u: live for u in uris if u == "b.md"}

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(decision_lineage, "memory_rows_by_identity_keys", by_identity)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(document_state, "head_facts", head_facts)


async def test_removal_effects_count_what_a_removal_would_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Removal(monkeypatch)
    got = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    assert got == {"a.md": (1, 1), "c.md": (0, 0)}


async def test_removal_effects_name_at_most_a_thousand_documents() -> None:
    with pytest.raises(ValueError):
        await decision_lineage.removal_effects("o", "docs", [f"{i}.md" for i in range(1001)])


M3 = "00000000-0000-0000-0000-0000000000a3"
M4 = "00000000-0000-0000-0000-0000000000a4"


class _Restore:
    """A deleted document's edges with each key's head (tombstoned or served), its
    author, the caller's namespaces, another writer's records and memory.restore, for
    `restorable_counts` and `restore_for_document`."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        edges: list[LineageEdge],
        heads: list[Any],
        *,
        others: frozenset[str] = frozenset(),
        restore: dict[str, Any] | None = None,
    ) -> None:
        self.restored: list[str] = []
        self.written: list[tuple[list[str], dict[str, Any]]] = []
        self.audited: list[tuple[str, list[str]]] = []
        by_key = {decision_lineage.memory_key_of(h): h for h in heads}
        answers = restore or {}

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            return [e for e in edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            return {k: [e for e in edges if e.key == k] for k in keys}

        async def by_identity(keys: Any, **kw: Any) -> Any:
            return {k: by_key[k[1:]] for k in keys if k[1:] in by_key}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            return {k: "worker:knowledge-source-sync" for k, _ in pairs}

        async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
            return ns != "secret"

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
            return {}

        async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> Any:
            if key in others:
                return SimpleNamespace(agent="planner", user_id="-", session_id="-")
            return None

        async def handle_memory_restore(input: Any) -> Any:
            self.restored.append(input.memory_key)
            answer = answers.get(input.memory_key, "restored")
            if isinstance(answer, BaseException):
                raise answer
            row = by_key[(input.namespace, AGENT, "-", "-", input.memory_key)]
            return MemoryRestoreOutput(
                restored=answer == "restored",
                expired=answer == "expired",
                memory_id=row.memory_id,
                version=row.version + 1,
            )

        async def set_edge_state(edges: Any, **kw: Any) -> int:
            self.written.append(([e.memory_id for e in edges], kw))
            return len(edges)

        async def emit_many(event: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
            self.audited.append((namespace, [s["memory_id"] for s in subjects]))

        from server.memory.app import restore as memory_restore

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(decision_lineage, "memory_rows_by_identity_keys", by_identity)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(decision_lineage.records, "live_writer_record", live_writer_record)
        monkeypatch.setattr(decision_lineage.audit, "emit_many", emit_many)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(memory_restore, "handle_memory_restore", handle_memory_restore)


async def test_restorable_counts_count_the_rows_a_restore_brings_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a naive UTC time as ClickHouse answers it is compared with an aware
    clock (a TypeError), or when a retirement past the window, an earlier incarnation's
    edge, the live edge of a frozen row, a privacy-marked edge or a namespace the caller
    may not read counts as restorable: a restore answers `replaced` or brings nothing
    back for each."""
    now = datetime.now(UTC).replace(tzinfo=None)
    gone = {"tombstoned_at": now, "source_trace": "decision_cascade:deleted"}
    fresh = _row("decision:fresh", memory_id=M1, **gone)
    old = _row("decision:old", memory_id=M2, **gone)
    unfrozen = _row("decision:unfrozen", memory_id=M3)
    pinned = _row("decision:pinned", memory_id=M4, pinned=True)
    # The key was mined again from another document: its head is a later row.
    remined = _row("decision:remined", memory_id=M2)
    marked = _row("decision:marked", memory_id=M2, **gone)
    hidden = _row("decision:hidden", namespace="secret", memory_id=M2, **gone)
    edges = [
        _edge(fresh, state="retired", changed_at=now - timedelta(days=2)),
        _edge(old, state="retired", changed_at=now - timedelta(days=20)),
        _edge(unfrozen),
        _edge(pinned),
        _edge(remined, memory_id=M1, state="retired", changed_at=now),
        _edge(marked, state="retired", cause="retention", changed_at=now),
        _edge(hidden, state="retired", changed_at=now),
    ]
    _Restore(monkeypatch, edges, [fresh, old, unfrozen, pinned, remined, marked, hidden])
    deleted_at = now - timedelta(days=1)
    got = (await decision_lineage.restorable_counts("o", "docs", {"a.md": deleted_at}))["a.md"]
    assert (got.retired, got.restorable) == (2, 2)
    assert got.ids == (M1, M3)
    first = now - timedelta(days=2) + decision_lineage.MEMORY_RESTORE_WINDOW
    assert got.until == first.replace(tzinfo=UTC)


async def test_a_restore_of_an_earlier_incarnations_document_restores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K's retired edge at the document names m1; K's head is m2, mined from another
    document and tombstoned by the cascade. Fails when the restore brings m2 back."""
    head = _row(
        memory_id=M2, tombstoned_at=datetime.now(UTC), source_trace="decision_cascade:deleted"
    )
    edge = _edge(head, memory_id=M1, state="retired", changed_at=datetime.now(UTC))
    fake = _Restore(monkeypatch, [edge], [head])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 1, 0)
    assert fake.restored == []


async def test_a_restore_leaves_a_decision_another_writer_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    taken, free = _row("decision:taken", memory_id=M1, **gone), _row("decision:free", **gone)
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in (taken, free)]
    fake = _Restore(monkeypatch, edges, [taken, free], others=frozenset({"decision:taken"}))
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 1, 0)
    assert fake.restored == ["decision:free"]
    key = decision_lineage.memory_key_of(free)
    assert fake.written == [([M2], {"state": "live", "judged_version": {key: 43}})]


async def test_a_restore_never_touches_a_refused_or_marked_edge_and_counts_readable_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refused edge's row or a privacy-marked one is restored (the first
    must stay rejected, the second is purged), or when a decision in a namespace the
    caller may not read is counted (it is still restored)."""
    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    refused = _row("decision:refused", memory_id=M1, **gone)
    marked = _row("decision:marked", memory_id=M3, **gone)
    hidden = _row("decision:hidden", namespace="secret", memory_id=M4, **gone)
    edges = [
        _edge(refused, state="refused"),
        _edge(marked, state="retired", cause="retention", changed_at=datetime.now(UTC)),
        _edge(hidden, state="retired", changed_at=datetime.now(UTC)),
    ]
    fake = _Restore(monkeypatch, edges, [refused, marked, hidden])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert fake.restored == ["decision:hidden"]
    assert fake.audited == [("secret", [M4])]


async def test_a_refusal_is_replaced_and_a_failure_counts_in_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A content refusal (422) or a blacklist pattern answers `replaced`; a backend
    failure counts in no outcome and leaves the edge `retired` for the worker's revive,
    while its siblings are still restored. Fails when a transient failure reads as
    `replaced`, or one decision's failure fails the others."""
    from fastapi import HTTPException

    from server.core.errors import BackendUnavailableError, ValidationError

    gone = {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}
    rows = [
        _row(f"decision:{name}", memory_id=mid, **gone)
        for name, mid in (("forgotten", M1), ("blacklisted", M2), ("down", M3), ("fine", M4))
    ]
    edges = [_edge(r, state="retired", changed_at=datetime.now(UTC)) for r in rows]
    answers = {
        "decision:forgotten": ValidationError("refused", reason="forgotten"),
        "decision:blacklisted": HTTPException(422, {"code": "BLACKLISTED"}),
        "decision:down": BackendUnavailableError("down"),
    }
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    fake = _Restore(monkeypatch, edges, rows, restore=answers)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 2, 0)
    assert sorted(fake.restored) == sorted(r.memory_key for r in rows)
    assert [ids for ids, _kw in fake.written] == [[M4]]
    assert noted == ["decisions_deferred"]


async def test_a_row_whose_key_is_pinned_is_not_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 409 of the pinned row that holds the key answers `replaced`, as a refused text
    does; another 409 is a failure and escapes."""
    from fastapi import HTTPException

    from server.memory.app import pin_guard

    row = _row(tombstoned_at=datetime.now(UTC), source_trace="decision_cascade:deleted")
    edge = _edge(row, state="retired")
    answers: dict[str, Any] = {row.memory_key: pin_guard.pinned_refusal(row.memory_key, "")}
    _Restore(monkeypatch, [edge], [row], restore=answers)
    assert await decision_lineage.restore_row("o", "ns", row.memory_key) is None
    assert await decision_lineage._restore_one("o", edge, {}) == "replaced"
    answers[row.memory_key] = HTTPException(409, {"code": "PRECONDITION_FAILED"})
    with pytest.raises(HTTPException):
        await decision_lineage.restore_row("o", "ns", row.memory_key)


async def test_pr_edges_count_as_live_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row that also cites a merged PR's description stays when its document goes: the PR
    edge is live with no document row and no privacy record at its address. A removed
    document's edge is not, nor one at a PR's address where a document was removed, or
    purged after a privacy removal. Records are read for the PR addresses with no row."""
    pr, stored, purged = (f"pr:github.com/acme/shop#{n}" for n in (7, 8, 9))
    cites = {"pr": pr, "gone": "gone.md", "stored": stored, "purged": purged}
    rows = {name: _row(f"decision:{name}") for name in cites}
    heads = {decision_lineage.memory_key_of(r): r for r in rows.values()}
    edges = {
        decision_lineage.memory_key_of(r): [_edge(r), _edge(r, cites[name])]
        for name, r in rows.items()
    }
    recorded: list[str] = []

    async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
        return {k: edges[k] for k in keys}

    async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        deleted = HeadFacts(1, True, None, "-", "d", 1, {}, ())
        return {u: deleted for u in uris if u in ("gone.md", stored)}

    async def removed_records_of(org: str, ns: str, uris: Any) -> dict[str, list[Removal]]:
        recorded.extend(uris)
        record = Removal("r1", "privacy", "retention", "purged", "", "", None, (), "")
        return {purged: [record]} if purged in uris else {}

    monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(document_removals, "removed_records_of", removed_records_of)
    got = await decision_lineage._live_elsewhere("o", "docs", {"a.md"}, heads)
    assert got == {decision_lineage.memory_key_of(rows["pr"])}
    assert sorted(recorded) == [pr, purged]


class _Marks:
    """A fake of the reads and the state write `mark_source` makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, edges: list[LineageEdge]) -> None:
        self.edges = edges
        self.pages: list[tuple[str, str]] = []
        self.by_documents: list[list[str]] = []
        self.sets: list[tuple[list[LineageEdge], dict[str, Any]]] = []
        self.short = 0
        self.lost: set[str] = set()  # keys rewritten since their read: not written
        monkeypatch.setattr(decision_sources, "edges_of_source", self.edges_of_source)
        monkeypatch.setattr(decision_sources, "edges_of_documents", self.edges_of_documents)
        monkeypatch.setattr(decision_sources, "set_edge_state", self.set_edge_state)

    async def edges_of_source(
        self, org: str, namespace: str, name: str, *, after: Any, limit: int
    ) -> list[LineageEdge]:
        self.pages.append(after)
        mine = sorted(
            (e for e in self.edges if e.source_name == name), key=lambda e: (e.key[4], e.source_uri)
        )
        return [e for e in mine if (e.key[4], e.source_uri) > after][:limit]

    async def edges_of_documents(
        self, org: str, doc_namespace: str, uris: Any, *, namespace: str
    ) -> list[LineageEdge]:
        assert namespace == doc_namespace
        self.by_documents.append(list(uris))
        return [e for e in self.edges if e.source_uri in uris]

    async def set_edge_state(self, edges: Any, **kw: Any) -> int:
        self.sets.append((list(edges), kw))
        return sum(e.key[4] not in self.lost for e in edges) - self.short


def _cited(key: str, uri: str = "a.md", **over: Any) -> LineageEdge:
    return _edge(_row(key, uri), uri, source_name="drive", **over)


async def test_mark_source_stamps_markable_edges_by_state_and_kept_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marks = _Marks(
        monkeypatch,
        [
            _cited("decision:1"),
            _cited("decision:2", state="retired"),
            _cited("decision:3", kept_by="pinned"),
            _cited("decision:4", state="kept"),  # a kept edge is not markable
            _cited("decision:5", cause="source_removed"),  # a privacy cause stands
            _cited("decision:6", "held.md"),
            _edge(_row("decision:7"), source_name="other"),
        ],
    )
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=lambda u: u == "held.md"
    )
    assert (out.marked, out.held, out.complete) == (3, ["held.md"], True)
    groups = [([e.key[4] for e in edges], kw) for edges, kw in marks.sets]
    assert groups == [
        (["decision:1"], dict(state="live", cause="rolling_expired", kept_by="", pass_id="p1")),
        (
            ["decision:3"],
            dict(state="live", cause="rolling_expired", kept_by="pinned", pass_id="p1"),
        ),
        (["decision:2"], dict(state="retired", cause="rolling_expired", kept_by="", pass_id="p1")),
    ]
    assert marks.pages == [("", "")]


async def test_mark_source_pages_by_key_and_narrows_to_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=lambda u: False
    )
    assert (out.marked, out.complete, out.after) == (5, True, ("decision:4", "4.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md"), ("decision:3", "3.md")]
    marks.sets.clear()
    await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=lambda u: False,
        uris=["2.md"],
    )
    assert marks.by_documents == [["2.md"]]
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:2"]]


async def test_mark_source_stops_between_pages_once_told_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p1",
        held=lambda u: False,
        stop=lambda: len(marks.pages) == 2,
    )
    # Each page read is stamped whole; the next call resumes past the last one.
    assert (out.marked, out.complete, out.after) == (4, False, ("decision:3", "3.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md")]
    marks.sets.clear()
    out = await decision_lineage.mark_source(
        "o",
        "docs",
        "drive",
        cause="rolling_expired",
        pass_id="p2",
        held=lambda u: False,
        after=out.after,
    )
    assert (out.marked, out.complete) == (1, True)
    assert [[e.key[4] for e in edges] for edges, _ in marks.sets] == [["decision:4"]]


async def test_mark_source_stops_at_a_page_written_short_and_resumes_at_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pages go on past a page with an edge rewritten since its read, or the
    position moves past that page: its edge must be read again."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    marks = _Marks(monkeypatch, [_cited(f"decision:{n}", f"{n}.md") for n in range(5)])
    marks.lost = {"decision:2"}
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=lambda u: False
    )
    assert (out.marked, out.complete, out.after) == (3, False, ("decision:1", "1.md"))
    assert marks.pages == [("", ""), ("decision:1", "1.md")]


async def test_a_short_stamp_is_incomplete_and_a_cause_must_be_a_privacy_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marks = _Marks(monkeypatch, [_cited("decision:1")])
    marks.short = 1
    out = await decision_lineage.mark_source(
        "o", "docs", "drive", cause="rolling_expired", pass_id="p1", held=lambda u: False
    )
    assert (out.marked, out.complete) == (0, False)
    with pytest.raises(ValueError, match="privacy cause"):
        await decision_lineage.mark_source(
            "o", "docs", "drive", cause="source_retired", pass_id="p1", held=lambda u: False
        )
