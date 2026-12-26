"""Loom.chunks takes no lightweight UPDATE, and every reader
decides liveness through one predicate."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.erasure.store import census as erasure_census
from server.knowledge.domain.live_chunks import LIVE_CHUNK_SQL_ALL, live_chunk_sql

ROOT = Path(__file__).resolve().parents[2]


def _server_py() -> list[Path]:
    return [p for p in (ROOT / "server").rglob("*.py") if "__pycache__" not in p.parts]


def test_no_server_code_updates_loom_chunks_in_place() -> None:
    """A lightweight UPDATE leaves a patch part that no merge folds in; under
    one ClickHouse skips the codes-first rescore (upstream #119885)."""
    pat = re.compile(r"UPDATE\s+loom\.chunks\b", re.I)
    hits = [f"{p.relative_to(ROOT)}" for p in _server_py() if pat.search(p.read_text())]
    assert not hits, hits


def test_liveness_is_decided_in_one_place() -> None:
    """The `doc_superseded_at` column an older erasure stamped alone is not liveness;
    only the predicate names it. One more statement does: a restore's fill of the index
    table copies retired ingestions that no erasure stamped, which the liveness predicate
    cannot select. So do the reads of a document's revisions, for the same reason: a retired
    ingestion is one of them unless an erasure stamped it. So does the select of the
    postings view: it leaves out only a chunk an erasure stamped, so an ingestion
    retired later keeps its postings and a restore writes none. So do the coded copy's
    fill and the counts and samples of the chunks it copies: the copy holds a retired
    ingestion's rows as the chunks do, and its reads leave them out. One of those counts,
    the namespaces the copy is to hold with their rows (`COPY_NAMESPACES`), is a constant
    of the vector index's domain, from which the copy's store reads it. An upgrade runs the
    fill, and counts the chunks of other widths it leaves out, before migration 441
    (`server/core/schema/prechecks.py`)."""
    allowed = {
        "server/knowledge/domain/live_chunks.py",
        "server/knowledge/store/vector_index.py",
        "server/knowledge/store/vector_copy.py",
        "server/core/vectors/index/domain.py",
        "server/knowledge/store/past_time.py",
        "server/knowledge/domain/chunk_terms.py",
        "server/core/schema/prechecks.py",
    }
    hits = []
    for p in _server_py():
        rel = str(p.relative_to(ROOT))
        if rel in allowed:
            continue
        if "doc_superseded_at IS NULL" in p.read_text():
            hits.append(rel)
    assert not hits, hits


def test_predicate_shape() -> None:
    def head(columns: str) -> str:
        return (
            f"doc_superseded_at IS NULL AND ({columns}) NOT IN (SELECT {columns}"
            " FROM loom.chunk_supersessions"
        )

    version = "source_uri, doc_version"
    assert LIVE_CHUNK_SQL_ALL == head(f"org, namespace, embedding_model, {version}") + ")"
    scoped = " WHERE org = {org:String} AND namespace"
    assert live_chunk_sql(namespace="ns") == (
        head(f"embedding_model, {version}") + scoped + " = {ns:String})"
    )
    several = head(f"namespace, embedding_model, {version}")
    assert live_chunk_sql(namespaces="nss") == several + scoped + " IN {nss:Array(String)})"
    assert live_chunk_sql(namespaces="nss", model="model") == (
        head(f"namespace, {version}")
        + scoped
        + " IN {nss:Array(String)} AND embedding_model = {model:String})"
    )
    assert live_chunk_sql(namespace_set="cands") == (
        several + " WHERE org = {org:String} AND has(cands, namespace))"
    )
    assert live_chunk_sql(namespace="ns", alias="c").startswith(
        "c.doc_superseded_at IS NULL AND (c.embedding_model, c.source_uri, c.doc_version) NOT IN"
    )


def test_a_scoped_predicate_names_exactly_one_namespace_form() -> None:
    """Fails when a statement can ask for the predicate without a namespace, which
    would read every namespace's retired ingestions, or with two forms."""
    one_of = "one of namespace, namespaces and namespace_set"
    with pytest.raises(ValueError, match=one_of):
        live_chunk_sql()
    with pytest.raises(ValueError, match=one_of):
        live_chunk_sql(namespace="ns", namespaces="nss")
    with pytest.raises(ValueError, match=one_of):
        live_chunk_sql(namespaces="nss", namespace_set="cands")


def test_every_chunk_writer_stamps_its_ingestion() -> None:
    """A chunk row without doc_version would read as a legacy (0) row and be
    retired by the first supersede of its uri, new ingestion or not."""
    # Every ingest path builds its rows with the one builder.
    for rel, n in (("server/knowledge/store/chunks.py", 1),):
        src = (ROOT / rel).read_text()
        assert src.count('"doc_superseded_at": None,') == n
        assert src.count('"doc_version": ') == n, rel


def test_side_table_is_classified_for_erasure() -> None:
    assert "loom.chunk_supersessions" in erasure_census.NO_MEMORY_CONTENT
