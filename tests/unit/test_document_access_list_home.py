"""A document row that carries an access list is stored only in a mirror, where each
reader's own access decides: the row builder refuses one in any other namespace, whose
every reader would read it, before either authority's store is written, and the store's
constraint admits the same names (docs/architecture/document-sources.md, The mirror)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.core.errors import ValidationError
from server.core.naming import mirror_name_sql
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import writes
from server.knowledge.domain import access_list
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import pg_documents
from server.knowledge.store.documents import DocumentRow
from tests.unit.embedder_tokens import CountsTokens
from tests.unit.schema_ddl import ddl
from tests.unit.source_claims_fake import claims as claims  # the fixture

MIRROR = "acl-0123456789abcdef01234567"
LISTED_ACCESS = access_list.AccessList(emails=("a@example.com",))
LISTED = access_list.to_json(LISTED_ACCESS)


def _built(namespace: str, existing: DocumentRow | None = None, **fields: Any) -> dict[str, Any]:
    if existing is not None:
        return dict(documents_repo.build_document_row(existing, namespace=namespace, **fields))
    return dict(
        documents_repo.build_document_row(
            prior=None,
            org="o",
            namespace=namespace,
            source_uri="u",
            content="c",
            version=1,
            **fields,
        )
    )


def _refused(namespace: str, existing: DocumentRow | None = None, **fields: Any) -> None:
    with pytest.raises(ValidationError) as refused:
        _built(namespace, existing, **fields)
    assert refused.value.extra["reason"] == "access_list_not_in_mirror"
    assert repr(namespace) in refused.value.message


def test_a_row_with_an_access_list_outside_a_mirror_is_refused() -> None:
    _refused("team", access_json=LISTED)
    # One character short of a mirror's name is an ordinary namespace.
    _refused(MIRROR[:-1], access_json=LISTED)


def test_the_same_row_in_a_mirror_builds_with_its_list() -> None:
    assert _built(MIRROR, access_json=LISTED)["access_json"] == LISTED


@pytest.mark.parametrize("namespace", ["team", MIRROR])
def test_a_row_without_an_access_list_builds_anywhere(namespace: str) -> None:
    assert _built(namespace)["access_json"] == ""
    assert _built(namespace, access_json="")["access_json"] == ""


def test_a_mirror_row_moved_into_an_ordinary_namespace_takes_no_list_unless_it_passes_one() -> None:
    held = DocumentRow(
        org="o",
        namespace=MIRROR,
        source_uri="u",
        doc_id="d",
        content="c",
        version=1,
        ingested_at=datetime(2026, 4, 1),
        access_json=LISTED,
    )
    # The builder carries no list: a move that passes none stores none.
    assert _built("team", held, version=2)["access_json"] == ""
    _refused("team", held, version=2, access_json=held.access_json)
    assert _built(MIRROR, held, version=2, access_json=LISTED)["access_json"] == LISTED


@pytest.mark.parametrize("namespace", ["team", MIRROR])
def test_a_tombstone_with_a_list_is_still_a_programming_error(namespace: str) -> None:
    with pytest.raises(ValueError, match="tombstone") as refused:
        _built(namespace, access_json=LISTED, superseded_at=datetime(2026, 5, 1))
    assert not isinstance(refused.value, ValidationError)


def test_the_store_constraint_admits_the_names_the_builder_admits() -> None:
    """`loom.documents`' CHECK constraint reads the mirror form `is_mirror_name` reads: a
    change to that form without a migration that changes the constraint fails here."""
    (constraint,) = [
        line for line in ddl("documents").splitlines() if "access_list_in_mirror_only" in line
    ]
    assert mirror_name_sql() in constraint


class _Embedder(CountsTokens):
    model_name = "fake"
    dim = 4

    async def embed(self, text: str) -> list[float]:
        return [0.0] * self.dim

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * self.dim for _ in texts]


def test_the_postgres_authority_writes_no_head_for_a_refused_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write is built, and refused, before its chunks, its Postgres head or its
    ClickHouse row is written."""
    written: list[str] = []

    async def _record(store: str, *a: Any, **kw: Any) -> int:
        written.append(store)
        return 0

    async def _none(*a: Any, **kw: Any) -> None:
        return None

    async def _zero(*a: Any, **kw: Any) -> int:
        return 0

    async def _no_heads(*a: Any, **kw: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(writes, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(documents_repo, "get_one", _none)
    monkeypatch.setattr(documents_repo, "head_versions", _no_heads)
    monkeypatch.setattr(chunks_repo, "find_doc_by_content_sha256", _none)
    monkeypatch.setattr(chunks_repo, "count_active_for_doc", _zero)
    monkeypatch.setattr(chunks_repo, "count_matching_chunk_hashes", _zero)
    monkeypatch.setattr(chunks_repo, "insert_chunks", lambda *a, **kw: _record("chunks"))
    monkeypatch.setattr(pg_documents, "commit", lambda *a, **kw: _record("pg_head"))
    monkeypatch.setattr(documents_repo, "publish", lambda *a, **kw: _record("ch_row"))
    body = KnowledgeUpsertInput(org="o", namespace="team", source_uri="doc-a", content="body")
    with pytest.raises(ValidationError) as refused:
        asyncio.run(writes.handle_knowledge_upsert(body, permissions=LISTED_ACCESS))
    assert refused.value.extra["reason"] == "access_list_not_in_mirror"
    assert written == []
