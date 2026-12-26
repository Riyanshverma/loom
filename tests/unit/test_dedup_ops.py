"""Unit tests for the dedup operator ops."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.hashing import sha256_value
from server.memory.domain.webhook_events import memory_change
from server.memory.store import pg_memory
from server.memory.store.dedup import DuplicateCluster
from server.memory.store.rows import MemoryRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.source_claims_fake import claims as claims  # the fixture


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "projection", "eligible"),
    [
        ("k" * 256, None, True),
        ("k" * 257, None, False),
        ("ok", pg_memory.Barrier({}), True),
        ("rewrite", pg_memory.Barrier({"finance": 2}), False),
        ("parked", pg_memory.Barrier({}, parked=True), False),
        ("unconfirmed", pg_memory.Barrier({}, marked=7), False),
    ],
)
async def test_memory_dedup_list_enriches_with_canonical(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    projection: pg_memory.Barrier | None,
    eligible: bool,
) -> None:
    from server.core import ch as ch_module
    from server.core import pg
    from server.memory import store as memory_repo
    from server.memory.api.models_graph import MemoryDedupListInput
    from server.memory.app.dedup import handle_memory_dedup_list

    async def barrier(org, namespaces, owed, *, parked, marked):
        assert namespaces == ["finance"] and owed == pg_memory.MEMORY_ROW
        assert parked == "history" and marked
        return projection

    monkeypatch.setattr(pg, "enabled", lambda: projection is not None)
    monkeypatch.setattr(pg_memory, "barrier", barrier)

    async def fake_clusters(*args, **kwargs):
        return [
            DuplicateCluster(
                canonical_id="canon-uuid-1",
                dup_count=2,
                dups=(
                    ("dup-uuid-A", "key_A", "agent-1", datetime(2026, 5, 18), 1),
                    ("dup-uuid-B", "key_B", "agent-2", datetime(2026, 5, 18), 1),
                ),
            ),
            DuplicateCluster(canonical_id="gone", dup_count=1, dups=()),
        ]

    ch = RecordingCH().on(
        "FROM loom.memory",
        [
            {
                "mid": "canon-uuid-1",
                "memory_key": key,
                "agent": "canonical-agent",
                "version": 1,
                "created_at": datetime(2026, 5, 17),
            }
        ],
    )
    monkeypatch.setattr(memory_repo, "find_duplicate_clusters", fake_clusters)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)

    out = await handle_memory_dedup_list(
        MemoryDedupListInput(
            org="clickhouse",
            namespace="finance",
        )
    )
    assert len(out.clusters) == 2
    assert out.clusters[1].canonical_key == ""
    assert not out.clusters[1].bulk_revision
    assert bool(out.clusters[0].bulk_revision) is eligible
    (read,) = ch.calls
    assert set(read.params["ids"]) == {"canon-uuid-1", "gone"}
    assert "value" not in read.sql
    assert out.clusters[0].canonical_created_at == datetime(2026, 5, 17)
    c = out.clusters[0]
    assert c.canonical_id == "canon-uuid-1"
    assert c.canonical_key == key
    assert c.canonical_agent == "canonical-agent"
    assert c.dup_count == 2
    assert [d.memory_key for d in c.duplicates] == ["key_A", "key_B"]


CANON = "11111111-1111-1111-1111-111111111111"
DUP = "22222222-2222-2222-2222-222222222222"


def _row(mid: str, key: str, **over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": mid,
        "org": "clickhouse",
        "namespace": "finance",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": key,
        "memory_type": "semantic",
        "value": "v",
        "confidence": 0.8,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 5, 18),
        "expires_at": None,
    }
    return MemoryRow(**(base | over))


def _pair(**dup_over: Any) -> dict[str, MemoryRow]:
    """A canonical row and its duplicate; both share key `k` under two agents."""
    return {
        CANON: _row(CANON, "k", agent="writer-1"),
        DUP: _row(
            DUP,
            "k",
            **({"agent": "writer-2", "status": "duplicate", "duplicate_of": CANON} | dup_over),
        ),
    }


def _fake_store(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, MemoryRow]
) -> tuple[list[str], list[str]]:
    from server.memory import store as memory_repo

    tombstoned: list[str] = []
    cleared: list[str] = []

    async def fake_get_by_id(
        memory_id: str, *, org: str, namespace: str, **_k: Any
    ) -> MemoryRow | None:
        row = rows.get(memory_id)
        # the read's org and namespace filters
        return row if row is not None and (row.org, row.namespace) == (org, namespace) else None

    async def fake_tombstone(
        org: str, mid: str, *, namespace: str, ch: Any = None, skip: Any = None
    ) -> list[Any]:
        row = rows[mid]
        if skip is not None and skip(row):
            return []
        tombstoned.append(mid)
        return [memory_change(row, row.version + 1)]

    async def fake_clear(
        org: str, mid: str, *, namespace: str, duplicate_of: str, ch: Any = None
    ) -> bool:
        cleared.append(mid)
        return True

    monkeypatch.setattr(memory_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(memory_repo, "tombstone_by_id", fake_tombstone)
    monkeypatch.setattr(memory_repo, "clear_duplicate_tag", fake_clear)
    return tombstoned, cleared


def _resolve_input(decision: str, **over: Any) -> Any:
    from server.memory.api.models_graph import MemoryDedupResolveInput

    base: dict[str, Any] = {
        "org": "clickhouse",
        "namespace": "finance",
        "canonical_id": CANON,
        "duplicate_id": DUP,
        "decision": decision,
        "confirm_canonical_key": "k",
    }
    return MemoryDedupResolveInput(**(base | over))


@pytest.mark.asyncio
async def test_resolve_keep_canonical_tombstones_the_duplicate_of_a_shared_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canonical and duplicate share key `k` under two agents: the
    duplicate id is the one tombstoned, never the canonical."""
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, cleared = _fake_store(monkeypatch, _pair())
    out = await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert out.duplicate_tombstoned is True
    assert out.canonical_tombstoned is False
    assert tombstoned == [DUP]
    assert cleared == []


@pytest.mark.asyncio
async def test_resolve_keep_duplicate_swaps_via_tombstone_and_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, cleared = _fake_store(monkeypatch, _pair())
    out = await handle_memory_dedup_resolve(_resolve_input("keep_duplicate"))
    assert out.canonical_tombstoned is True
    assert tombstoned == [CANON]
    assert cleared == [DUP]


@pytest.mark.asyncio
async def test_resolve_keep_both_clears_duplicate_tag_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, cleared = _fake_store(monkeypatch, _pair())
    out = await handle_memory_dedup_resolve(_resolve_input("keep_both"))
    assert out.canonical_tombstoned is False
    assert out.duplicate_tombstoned is False
    assert (out.canonical_key, out.duplicate_key) == ("k", "k")
    assert tombstoned == []
    assert cleared == [DUP]


@pytest.mark.asyncio
async def test_resolve_confirm_mismatch_raises_400(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, _ = _fake_store(monkeypatch, _pair())
    with pytest.raises(HTTPException) as exc:
        await handle_memory_dedup_resolve(
            _resolve_input("keep_canonical", confirm_canonical_key="WRONG")
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "CONFIRM_CANONICAL_KEY_MISMATCH"
    assert tombstoned == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "duplicate_id"),
    [
        pytest.param({}, DUP, id="missing"),
        pytest.param(_pair() | {"not-a-uuid": _pair()[DUP]}, "not-a-uuid", id="not-a-uuid"),
        pytest.param(
            _pair(duplicate_of="33333333-3333-3333-3333-333333333333"),
            DUP,
            id="other-canonical",
        ),
        pytest.param(_pair(status="active"), DUP, id="not-a-duplicate"),
        pytest.param(_pair(namespace="other"), DUP, id="duplicate-in-other-namespace"),
        pytest.param(
            _pair() | {CANON: _row(CANON, "k", namespace="other")},
            DUP,
            id="canonical-in-other-namespace",
        ),
        pytest.param(_pair(org="other-org"), DUP, id="duplicate-in-other-org"),
        pytest.param(
            _pair() | {CANON: _row(CANON, "k", org="other-org")},
            DUP,
            id="canonical-in-other-org",
        ),
        pytest.param({DUP: _pair()[DUP]}, DUP, id="canonical-gone"),
    ],
)
async def test_resolve_a_row_that_is_not_the_pair_raises_404(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, MemoryRow], duplicate_id: str
) -> None:
    """A live row that is not this pair's duplicate is never tombstoned."""
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, cleared = _fake_store(monkeypatch, rows)
    with pytest.raises(HTTPException) as exc:
        await handle_memory_dedup_resolve(
            _resolve_input("keep_canonical", duplicate_id=duplicate_id)
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "DEDUP_PAIR_NOT_FOUND"
    assert (tombstoned, cleared) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["{%s}", "urn:uuid:%s", "%s"])
async def test_resolve_reads_the_dashed_form_of_any_uuid_spelling(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """ClickHouse parses only the dashed form, so the braced and urn: spellings
    Python accepts are read as the row they name."""
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, _ = _fake_store(monkeypatch, _pair())
    await handle_memory_dedup_resolve(
        _resolve_input(
            "keep_canonical",
            canonical_id=spelling % CANON.upper(),
            duplicate_id=spelling % DUP,
        )
    )
    assert tombstoned == [DUP]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "locked"), [("keep_canonical", DUP), ("keep_duplicate", CANON)]
)
async def test_resolve_refuses_to_tombstone_a_locked_side(
    monkeypatch: pytest.MonkeyPatch, decision: str, locked: str
) -> None:
    from server.memory.app.dedup import handle_memory_dedup_resolve

    rows = _pair()
    rows[locked] = rows[locked].model_copy(update={"lock_mode": "no_delete"})
    tombstoned, cleared = _fake_store(monkeypatch, rows)
    with pytest.raises(HTTPException) as exc:
        await handle_memory_dedup_resolve(_resolve_input(decision))
    assert exc.value.status_code == 423
    assert (tombstoned, cleared) == ([], [])


_OLD_CALL: dict[str, Any] = {
    "org": "clickhouse",
    "namespace": "finance",
    "canonical_key": "k",
    "duplicate_key": "k",
    "decision": "keep_canonical",
    "confirm_canonical_key": "k",
}


@pytest.mark.asyncio
async def test_resolve_serves_the_removed_keys_and_names_them_in_ignored_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`canonical_key` / `duplicate_key` are removed: a call that carries the ids
    is served by id, and the keys it still sends are named, never applied."""
    from server.memory.api.models_graph import MemoryDedupResolveInput
    from server.memory.app.dedup import handle_memory_dedup_resolve
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import arg_check

    op = OPERATIONS_BY_NAME["memory.dedup_resolve"]
    args = _OLD_CALL | {"canonical_id": CANON, "duplicate_id": DUP, "duplicate_key": "other"}
    assert arg_check.named_argument_error(op, args) is None
    tombstoned, _ = _fake_store(monkeypatch, _pair())
    out = await handle_memory_dedup_resolve(MemoryDedupResolveInput.model_validate(args))
    assert tombstoned == [DUP]
    body = arg_check.response_body(op, args, out)
    assert body["ignored_args"] == ["canonical_key", "duplicate_key"]
    assert arg_check.header_value(op, args, out) == "canonical_key,duplicate_key"


@pytest.mark.asyncio
async def test_resolve_names_no_ignored_args_when_the_keys_are_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.dedup import handle_memory_dedup_resolve

    _fake_store(monkeypatch, _pair())
    out = await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert out.ignored_args == []


def test_resolve_with_only_the_removed_keys_fails_validation_naming_the_ids() -> None:
    """Without the ids the call names no pair: validation fails on the two id
    fields before the handler runs, so nothing is tombstoned."""
    from pydantic import ValidationError

    from server.memory.api.models_graph import MemoryDedupResolveInput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import arg_check

    op = OPERATIONS_BY_NAME["memory.dedup_resolve"]
    assert arg_check.named_argument_error(op, _OLD_CALL) is None
    with pytest.raises(ValidationError) as exc:
        MemoryDedupResolveInput.model_validate(_OLD_CALL)
    missing = {e["loc"][0] for e in exc.value.errors() if e["type"] == "missing"}
    assert missing == {"canonical_id", "duplicate_id"}


@pytest.mark.asyncio
async def test_knowledge_dedup_list_doc_clusters_only_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDedupListInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_list
    from server.knowledge.store import chunks as knowledge_repo

    async def fake_doc_clusters(*a, **kw):
        return [
            {
                "content_sha256": "hash-1",
                "doc_count": 2,
                "docs": [
                    ("doc-A", "s3://docs/A.pdf", "Q1 policy", datetime(2026, 5, 18)),
                    ("doc-B", "s3://docs/B.pdf", "Q1 policy v2", datetime(2026, 5, 18)),
                ],
            },
        ]

    chunk_called = {"v": False}

    async def fake_chunk_clusters(*a, **kw):
        chunk_called["v"] = True
        return []

    monkeypatch.setattr(knowledge_repo, "find_doc_duplicate_clusters", fake_doc_clusters)
    monkeypatch.setattr(knowledge_repo, "find_chunk_duplicate_clusters", fake_chunk_clusters)

    out = await handle_knowledge_dedup_list(
        KnowledgeDedupListInput(
            org="clickhouse",
            namespace="finance",
        )
    )
    assert len(out.doc_clusters) == 1
    assert out.doc_clusters[0].doc_count == 2
    assert chunk_called["v"] is False
    assert out.chunk_clusters == []


@pytest.mark.asyncio
async def test_knowledge_dedup_list_loads_chunk_clusters_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDedupListInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_list
    from server.knowledge.store import chunks as knowledge_repo

    async def fake_doc_clusters(*a, **kw):
        return []

    async def fake_chunk_clusters(*a, **kw):
        return [
            {
                "content_sha256": "chunk-hash-1",
                "chunk_count": 5,
                "uri_count": 3,
                "samples": [("s3://docs/A.pdf", 0), ("s3://docs/B.pdf", 2)],
            },
        ]

    monkeypatch.setattr(knowledge_repo, "find_doc_duplicate_clusters", fake_doc_clusters)
    monkeypatch.setattr(knowledge_repo, "find_chunk_duplicate_clusters", fake_chunk_clusters)

    out = await handle_knowledge_dedup_list(
        KnowledgeDedupListInput(
            org="clickhouse",
            namespace="finance",
            include_chunk_clusters=True,
        )
    )
    assert len(out.chunk_clusters) == 1
    assert out.chunk_clusters[0].chunk_count == 5
    assert out.chunk_clusters[0].uri_count == 3


def _fake_retirement(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The addresses the resolve retires; the heads it judges first, read under the claim,
    are none."""
    from server.knowledge.app import source_claims
    from server.knowledge.store import chunks as knowledge_repo

    superseded: list[str] = []

    async def fake_supersede(org, ns, uri, *, when, ch=None):
        superseded.append(uri)

    async def no_heads(org: str, ns: str, read: dict[str, None]) -> source_claims.Heads:
        return source_claims.Heads(rows=dict(read), moved=frozenset())

    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", fake_supersede)
    monkeypatch.setattr(source_claims, "heads_under_claim", no_heads)
    return superseded


@pytest.mark.asyncio
async def test_knowledge_resolve_keep_canonical_supersedes_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDedupResolveInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_resolve

    superseded = _fake_retirement(monkeypatch)

    out = await handle_knowledge_dedup_resolve(
        KnowledgeDedupResolveInput(
            org="clickhouse",
            namespace="finance",
            canonical_uri="s3://docs/A.pdf",
            duplicate_uri="s3://docs/B.pdf",
            decision="keep_canonical",
            confirm_duplicate_uri="s3://docs/B.pdf",
        )
    )
    assert out.superseded_uri == "s3://docs/B.pdf"
    assert superseded == ["s3://docs/B.pdf"]


@pytest.mark.asyncio
async def test_knowledge_resolve_swap_supersedes_canonical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDedupResolveInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_resolve

    superseded = _fake_retirement(monkeypatch)

    out = await handle_knowledge_dedup_resolve(
        KnowledgeDedupResolveInput(
            org="clickhouse",
            namespace="finance",
            canonical_uri="s3://docs/A.pdf",
            duplicate_uri="s3://docs/B.pdf",
            decision="swap",
            confirm_duplicate_uri="s3://docs/B.pdf",
        )
    )
    assert out.superseded_uri == "s3://docs/A.pdf"
    assert superseded == ["s3://docs/A.pdf"]


@pytest.mark.asyncio
@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
async def test_knowledge_resolve_names_a_document_carrying_a_removal_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """The head the resolve retires is noted when the caller's label scope admits it: the
    call's audit row, which names its URI, carries the label of a document that carries a
    removal, and none for a plain one. The read leaves no document out, so one the scope
    leaves out is noted for none: the caller's own audit row stays listed to it."""
    import json
    from types import SimpleNamespace

    from server.core import label_scope, request_work
    from server.knowledge.api.models_knowledge import KnowledgeDedupResolveInput
    from server.knowledge.app import document_rules, source_claims
    from server.knowledge.app.dedup import handle_knowledge_dedup_resolve
    from server.observability.audit import audit_row, input_subject

    removal = "finance#0:default_label"
    removed = [True]
    _fake_retirement(monkeypatch)

    async def heads(org: str, ns: str, read: dict[str, None]) -> source_claims.Heads:
        rows = {
            uri: SimpleNamespace(
                org=org,
                namespace=ns,
                source_uri=uri,
                doc_id="d-1",
                reach_removed=[removal] if removed[0] else [],
            )
            for uri in read
        }
        return source_claims.Heads(rows=rows, moved=frozenset())

    async def admits(*_: Any, **__: Any) -> None:
        return None

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"finance": (removal,)})

    monkeypatch.setattr(source_claims, "heads_under_claim", heads)
    monkeypatch.setattr(document_rules, "judge", admits)
    if not admitted:
        monkeypatch.setattr(label_scope, "_loader", load)
    body = KnowledgeDedupResolveInput(
        org="clickhouse",
        namespace="finance",
        canonical_uri="s3://docs/A.pdf",
        duplicate_uri="s3://docs/B.pdf",
        decision="keep_canonical",
        confirm_duplicate_uri="s3://docs/B.pdf",
    )
    label = {
        "namespace": "finance",
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [removal],
    }
    for labels in ([label], None):
        removed[0] = labels is not None
        with request_work.bind(request_work.RequestWork()):
            await handle_knowledge_dedup_resolve(body)
            row = audit_row(
                "knowledge.dedup_resolve", "clickhouse", "finance", "x", input_subject(body)
            )
        stored = json.loads(row["subject"])
        assert stored.get("row_labels") == (labels if admitted else None), stored


@pytest.mark.asyncio
async def test_knowledge_resolve_confirm_mismatch_raises_400() -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDedupResolveInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_resolve

    with pytest.raises(HTTPException) as exc:
        await handle_knowledge_dedup_resolve(
            KnowledgeDedupResolveInput(
                org="clickhouse",
                namespace="finance",
                canonical_uri="A",
                duplicate_uri="B",
                decision="keep_canonical",
                confirm_duplicate_uri="WRONG",
            )
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "CONFIRM_DUPLICATE_URI_MISMATCH"


@pytest.mark.asyncio
async def test_dedup_ops_registered_admin_audited_appropriately() -> None:
    from server.knowledge.api.ops_knowledge import OPERATIONS as KOPS
    from server.memory.api.ops_memory import OPERATIONS as MOPS
    from server.operations.base import Role

    mem_list = next(o for o in MOPS if o.name == "memory.dedup_list")
    assert mem_list.required_role == Role.ADMIN
    assert mem_list.audit is False

    mem_resolve = next(o for o in MOPS if o.name == "memory.dedup_resolve")
    assert mem_resolve.required_role == Role.ADMIN
    assert mem_resolve.audit is True

    kn_list = next(o for o in KOPS if o.name == "knowledge.dedup_list")
    assert kn_list.required_role == Role.ADMIN
    assert kn_list.audit is False

    kn_resolve = next(o for o in KOPS if o.name == "knowledge.dedup_resolve")
    assert kn_resolve.required_role == Role.ADMIN
    assert kn_resolve.audit is True


@pytest.mark.asyncio
async def test_clear_duplicate_tag_writes_a_full_version_and_mirrors_it(monkeypatch) -> None:
    """The flip is a new version row (history and rollback see it through
    memory_versions; an ALTER UPDATE mutation never reaches the view) carrying
    every column, and the search mirror follows it to 'active'."""
    from server.memory.store import dedup
    from server.memory.store import rows as mr
    from tests.unit.test_rmt_write_is_typed import _every_column_row

    existing = _every_column_row().model_copy(
        update={"status": "duplicate", "duplicate_of": "canon-id"}
    )

    async def _get_by_id(mid, *, org=None, ch=None, strong=False, **_):
        assert (mid, org, strong) == (existing.memory_id, "src-org", True)
        return existing

    class _CH:
        def __init__(self) -> None:
            self.inserts: list[tuple[str, list[dict]]] = []
            self.executed: list[str] = []

        async def execute(self, sql, params=None):
            self.executed.append(sql)

        async def query_all(self, sql, params=None):
            if "FROM loom.memory_refusals" in sql:
                return []
            if "FROM loom.memory FINAL" in sql and "PREWHERE (org, namespace" in sql:
                return next(
                    (rows for table, rows in reversed(self.inserts) if table == "loom.memory"),
                    [mr.build_memory_version_row(existing)],
                )
            return [
                mr.build_embedding_row(
                    **{
                        c: getattr(existing, c)
                        for c in (
                            "org",
                            "namespace",
                            "agent",
                            "user_id",
                            "session_id",
                            "memory_key",
                        )
                    },
                    status="duplicate",
                    version=existing.version,
                    content_sha256=sha256_value(existing.value),
                )
            ]

        async def insert(self, table, rows, settings=None):
            self.inserts.append((table, rows))

    monkeypatch.setattr(dedup, "get_by_id", _get_by_id)
    ch = _CH()
    assert (
        await dedup.clear_duplicate_tag(
            "src-org", existing.memory_id, namespace="n", duplicate_of="canon-id", ch=ch
        )
        is True
    )
    assert ch.executed == []  # no mutation
    (table, rows), (emb_table, emb_rows) = ch.inserts
    assert table == "loom.memory" and set(rows[0]) == set(mr.MEMORY_PERSISTED_COLS)
    row = rows[0]
    assert (row["status"], row["duplicate_of"]) == ("active", "")
    assert row["version"] > existing.version
    # every other column carried from the live row
    assert row["tags"] == ["t1"] and row["evidence_count"] == 4 and row["recall_count"] == 3
    assert emb_table == "loom.memory_embeddings" and emb_rows[0]["status"] == "active"


@pytest.mark.asyncio
async def test_clear_duplicate_tag_on_a_missing_row_writes_nothing(monkeypatch) -> None:
    from server.memory.store import dedup

    async def _none(*_a, **_k):
        return None

    class _CH:
        async def insert(self, *a, **k):
            raise AssertionError("no write")

    monkeypatch.setattr(dedup, "get_by_id", _none)
    assert (
        await dedup.clear_duplicate_tag("o", "x", namespace="n", duplicate_of="c", ch=_CH())
        is False
    )


@pytest.mark.asyncio
async def test_clear_duplicate_tag_leaves_a_duplicate_of_another_canonical(monkeypatch) -> None:
    from server.memory.store import dedup
    from tests.unit.test_rmt_write_is_typed import _every_column_row

    flagged = _every_column_row().model_copy(
        update={"status": "duplicate", "duplicate_of": "other-canon"}
    )

    async def _get_by_id(*_a, **_k):
        return flagged

    class _CH:
        async def insert(self, *a, **k):
            raise AssertionError("no write")

    monkeypatch.setattr(dedup, "get_by_id", _get_by_id)
    assert (
        await dedup.clear_duplicate_tag("o", "x", namespace="n", duplicate_of="canon-id", ch=_CH())
        is False
    )


@pytest.mark.asyncio
async def test_keep_duplicate_clears_the_flag_before_it_tombstones_the_canonical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure between the two writes leaves both live and the pair out of the queue,
    never a duplicate pointing at a deleted canonical."""
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    _fake_store(monkeypatch, _pair())
    order: list[str] = []

    async def clear(org: str, mid: str, **_: Any) -> bool:
        order.append("clear")
        return True

    async def tombstone(org: str, mid: str, **_: Any) -> list[Any]:
        order.append("tombstone")
        return []

    monkeypatch.setattr(memory_repo, "clear_duplicate_tag", clear)
    monkeypatch.setattr(memory_repo, "tombstone_by_id", tombstone)
    await handle_memory_dedup_resolve(_resolve_input("keep_duplicate"))
    assert order == ["clear", "tombstone"]


@pytest.mark.asyncio
async def test_a_decision_over_a_duplicate_gone_since_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A duplicate resolved, deleted or flagged anew since the pair was read (a racing
    keep_canonical) clears nothing, and the canonical is not tombstoned: keep_duplicate
    and keep_both answer alike."""
    from fastapi import HTTPException

    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    tombstoned, _ = _fake_store(monkeypatch, _pair())

    async def gone(org: str, mid: str, **_: Any) -> bool:
        return False

    monkeypatch.setattr(memory_repo, "clear_duplicate_tag", gone)
    for decision in ("keep_duplicate", "keep_both"):
        with pytest.raises(HTTPException) as e:
            await handle_memory_dedup_resolve(_resolve_input(decision))
        assert e.value.status_code == 404 and tombstoned == []


@pytest.mark.asyncio
async def test_keep_canonical_leaves_a_duplicate_cleared_since_it_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keep_both racing it cleared the flag: the row is an ordinary memory now, and
    keep_canonical deletes nothing."""
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    pair = _pair()
    _fake_store(monkeypatch, pair)
    seen: list[bool] = []

    async def tombstone(org: str, mid: str, *, skip: Any = None, **_: Any) -> list[Any]:
        cleared = pair[mid].model_copy(update={"status": "active", "duplicate_of": ""})
        seen.append(skip(cleared))
        return []

    monkeypatch.setattr(memory_repo, "tombstone_by_id", tombstone)
    with pytest.raises(HTTPException) as e:
        await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert e.value.status_code == 404 and seen == [True]


@pytest.mark.asyncio
async def test_keep_canonical_refuses_a_duplicate_locked_since_it_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    pair = _pair()
    _fake_store(monkeypatch, pair)

    async def tombstone(org: str, mid: str, *, skip: Any = None, **_: Any) -> list[Any]:
        skip(pair[mid].model_copy(update={"lock_mode": "no_delete"}))
        return []

    monkeypatch.setattr(memory_repo, "tombstone_by_id", tombstone)
    with pytest.raises(HTTPException) as e:
        await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert e.value.status_code == 423


def _moved(
    monkeypatch: pytest.MonkeyPatch, side: str = DUP, *, times: int = 1, **rewritten: Any
) -> list[str]:
    """The real delete by id over a `side` of the pair that changes, `times` over, between
    the head it reads and its insert: the heads read hold `rewritten` from then on. Returns
    the ids deleted."""
    from server.memory.store import lifecycle

    pair, deleted = _pair(), []
    real = lifecycle.tombstone_by_id
    _fake_store(monkeypatch, pair)
    moves = 0

    async def cascade(
        _org: str, ids: list[str], *, skip: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        nonlocal moves
        head = pair[ids[0]]
        if skip(head):
            return []
        if moves < times:
            moves += 1
            pair[side] = head.model_copy(update={"version": head.version + 2, **rewritten})
            raise pg_memory.AdmissionContendedError("the memory changed while it was read")
        deleted.append(ids[0])
        return [memory_change(head, head.version + 2)]

    monkeypatch.setattr("server.memory.store.tombstone_by_id", real)
    monkeypatch.setattr(lifecycle, "tombstone_cascade_by_ids", cascade)
    return deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rewritten", "answer"),
    [
        ({"status": "active", "duplicate_of": "", "value": "another text"}, 404),
        ({"lock_mode": "no_delete"}, 423),
        ({"tags": ["touched"]}, 200),
    ],
    ids=["rewritten", "locked", "touched"],
)
async def test_keep_canonical_judges_a_duplicate_that_moved_before_its_delete_again(
    monkeypatch: pytest.MonkeyPatch, rewritten: dict[str, Any], answer: int
) -> None:
    """Fails when a duplicate rewritten or locked between the read and the delete is
    answered `duplicate_tombstoned` and announced, or when one that only moved is not
    deleted."""
    from server.memory.app import webhooks
    from server.memory.app.dedup import handle_memory_dedup_resolve

    deleted = _moved(monkeypatch, **rewritten)
    announced: list[Any] = []

    async def announce(changes: list[Any]) -> None:
        announced.extend(changes)

    monkeypatch.setattr(webhooks, "announce", announce)
    if answer == 200:
        out = await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
        assert out.duplicate_tombstoned and deleted == [DUP] and len(announced) == 1
        return
    with pytest.raises(HTTPException) as e:
        await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert e.value.status_code == answer and deleted == announced == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rewritten", "times", "gone"),
    [
        ({"value": "another text", "content_sha256": "b" * 64}, 1, False),
        ({"tags": ["touched"]}, 1, True),
        ({"tags": ["touched"]}, 10**6, False),
    ],
    ids=["rewritten", "touched", "touched_at_every_try"],
)
async def test_keep_duplicate_deletes_only_the_text_the_pair_was_read_with(
    monkeypatch: pytest.MonkeyPatch, rewritten: dict[str, Any], times: int, gone: bool
) -> None:
    """Fails when a canonical rewritten while the call runs loses its new text, or when one
    that stays is answered as deleted, or as a 503: with the flag cleared, the request sent
    again finds no pair."""
    from server.memory.app import webhooks
    from server.memory.app.dedup import handle_memory_dedup_resolve

    deleted = _moved(monkeypatch, CANON, times=times, **rewritten)
    announced: list[Any] = []

    async def announce(changes: list[Any]) -> None:
        announced.extend(changes)

    monkeypatch.setattr(webhooks, "announce", announce)
    out = await handle_memory_dedup_resolve(_resolve_input("keep_duplicate"))
    assert out.canonical_tombstoned is gone
    assert deleted == ([CANON] if gone else []) and len(announced) == gone


@pytest.mark.asyncio
async def test_keep_duplicate_refuses_a_canonical_locked_since_it_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    pair = _pair()
    _fake_store(monkeypatch, pair)

    async def tombstone(org: str, mid: str, *, skip: Any = None, **_: Any) -> list[Any]:
        skip(pair[mid].model_copy(update={"lock_mode": "no_delete"}))
        return []

    monkeypatch.setattr(memory_repo, "tombstone_by_id", tombstone)
    with pytest.raises(HTTPException) as e:
        await handle_memory_dedup_resolve(_resolve_input("keep_duplicate"))
    assert e.value.status_code == 423


@pytest.mark.asyncio
async def test_a_pair_resolved_since_answers_not_found_whatever_its_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.dedup import handle_memory_dedup_resolve

    pair = _pair()
    _fake_store(monkeypatch, pair)

    async def tombstone(org: str, mid: str, *, skip: Any = None, **_: Any) -> list[Any]:
        resolved = {"status": "active", "duplicate_of": "", "lock_mode": "no_delete"}
        assert skip(pair[mid].model_copy(update=resolved)) is True
        return []

    monkeypatch.setattr(memory_repo, "tombstone_by_id", tombstone)
    with pytest.raises(HTTPException) as e:
        await handle_memory_dedup_resolve(_resolve_input("keep_canonical"))
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_a_withheld_copy_answers_as_a_missing_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the duplicate listing scans the copies of a source nobody verified
    within the bound: both statements carry the term that leaves the source's addresses
    out, with its values bound, and a namespace with nothing withheld adds no term."""
    from server.knowledge.api.models_knowledge import KnowledgeDedupListInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_list
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.withheld_copies import SOURCE_ID, withhold

    ch = RecordingCH().on("GROUP BY content_sha256", []).install(monkeypatch)
    plain = KnowledgeDedupListInput(org="acme", namespace="plain", include_chunk_clusters=True)
    await handle_knowledge_dedup_list(plain)
    unfiltered = [call.sql for call in ch.calls]
    assert len(unfiltered) == 2
    assert [set(call.params) for call in ch.calls] == [
        {"org", "lim", "ls_t0"},
        {"org", "ns", "lim", "ls_t0"},
    ]

    withhold("acme", "finance")
    ch.calls.clear()
    out = await handle_knowledge_dedup_list(
        KnowledgeDedupListInput(org="acme", namespace="finance", include_chunk_clusters=True)
    )
    assert out.doc_clusters == [] and out.chunk_clusters == []
    assert ["loom.documents" in call.sql for call in ch.calls] == [True, False]
    for call, sql in zip(ch.calls, unfiltered, strict=True):
        assert call.sql != sql and "startsWith(source_uri, {wh_prefix:String})" in call.sql
        assert [tuple(pair) for pair in call.params["wh_pairs"]] == [("finance", SOURCE_ID)]
        assert SOURCE_ID not in call.sql


@pytest.mark.asyncio
async def test_the_duplicate_list_refuses_a_request_a_field_class_is_hidden_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the duplicate list, with `include_chunk_clusters` or without it, reads
    a document or a chunk or names a title for a request a field class of the namespace
    is hidden from: an admin under an audience, an agent of a bot, a person whose call
    runs through a bot, or a person or a bot on a call a trusted caller carries; or when
    it refuses the admin alone; or when the refusal names a value or a party of the
    request."""
    from server.auth import reach
    from server.core.errors import AuthInsufficientError
    from server.core.field_classes import Declaration
    from server.knowledge.api.models_knowledge import KnowledgeDedupListInput
    from server.knowledge.app.dedup import handle_knowledge_dedup_list
    from server.knowledge.store import chunks as knowledge_repo
    from tests.unit._field_class_world import parties_world, requests_with_another_party
    from tests.unit.principals import acting_as, principal

    title, reads = "Call with ACME-7", []

    async def doc_clusters(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        reads.append((org, namespace))
        return [
            {
                "content_sha256": "hash-1",
                "doc_count": 2,
                "docs": [
                    ("doc-1", "doc://made-up/one", title, datetime(2026, 5, 18)),
                    ("doc-2", "doc://made-up/two", title, datetime(2026, 5, 18)),
                ],
            },
        ]

    async def chunk_clusters(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        reads.append((org, namespace, "chunks"))
        return []

    monkeypatch.setattr(knowledge_repo, "find_doc_duplicate_clusters", doc_clusters)
    monkeypatch.setattr(knowledge_repo, "find_chunk_duplicate_clusters", chunk_clusters)
    parties_world(monkeypatch, [Declaration("a", "customer", "customer_id", "facet:t/customer")])
    body = KnowledgeDedupListInput(org="org-a", namespace="a")
    with_chunks = KnowledgeDedupListInput(org="org-a", namespace="a", include_chunk_clusters=True)

    alone = principal("admin", org="org-a", namespaces=("a",), subject="ci", service_account=False)
    with acting_as(alone):
        out = await handle_knowledge_dedup_list(body)
    assert [d["title"] for d in out.doc_clusters[0].docs] == [title, title]
    assert reads == [("org-a", "a")]

    reads.clear()
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.dedup_list", org="org-a", namespace="a"
    )
    for auth, bound in requests:
        for sent in (body, with_chunks):
            with acting_as(auth), reach.bound(bound):
                with pytest.raises(AuthInsufficientError) as refused:
                    await handle_knowledge_dedup_list(sent)
            assert refused.value.extra["reason"] == "field_class_not_granted"
            named = ("ACME-7", "helper", "group:g", "u1", "gateway")
            assert not any(word in refused.value.message for word in named)
    assert reads == []
